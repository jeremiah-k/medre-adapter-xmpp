"""SDK-free pipeline fake with the real codec and native payload validation."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timezone
from typing import cast
from uuid import uuid4
from xml.etree.ElementTree import Element, SubElement

from medre.core.contracts.adapter import (
    AdapterContext,
    AdapterHandoffResult,
    AdapterInfo,
    AdapterPermanentError,
    AdapterSendError,
)
from medre.core.contracts.typing import TypingSignal, TypingUpdate
from medre.core.events.canonical import CanonicalEvent
from medre.core.rendering.renderer import RenderingResult
from medre.core.supervision.diagnostic_contract import COMMON_DIAGNOSTIC_KEYS

from .adapter import XMPPAdapter, validate_payload
from .codec import CLIENT
from .config import XMPPConfig


class FakeXMPPAdapter(XMPPAdapter):
    def __init__(
        self,
        adapter_id: str,
        config: XMPPConfig | None = None,
        *,
        fetcher: Callable[..., Awaitable[bytes]] | None = None,
    ) -> None:
        super().__init__(
            config
            or XMPPConfig(
                adapter_id,
                jid="medre@example.org/bridge",
                rooms=("bridge@conference.example.org",),
            ),
            fetcher=fetcher,
        )
        self.delivered_payloads: list[RenderingResult] = []
        self.delivered_attachments: list[dict[str, object]] = []
        self.typing_updates: list[TypingUpdate] = []
        self._started = False

    async def start(self, ctx: AdapterContext) -> None:
        self.ctx = ctx
        self._mark_started(ctx)
        self._started = True

    async def stop(self, timeout: float = 5.0) -> None:
        self._started = False

    async def send_typing(self, update: TypingUpdate) -> None:
        """Record bounded desired activity without claiming native delivery."""
        if not self._started or update.target.adapter_id != self.adapter_id:
            raise AdapterSendError("Fake typing adapter is stopped or mismatched")
        self.typing_updates.append(update)
        if len(self.typing_updates) > 1000:
            del self.typing_updates[:-1000]

    async def simulate_typing(self, activity: TypingSignal) -> bool:
        """Publish immutable activity only through the injected source-bound sink."""
        if not self._started or self.ctx is None or self.ctx.publish_typing is None:
            return False
        return await self.ctx.publish_typing(activity)

    async def deliver(self, result: RenderingResult) -> AdapterHandoffResult:
        # Core constructs fake providers by instance ID; explicit route channels
        # can differ from the sample address. Preserve validation of body/type
        # while permitting configured conversations in this pipeline-only fake.
        from dataclasses import replace

        config = self.config
        target_channel = result.target_channel
        if target_channel is not None and target_channel not in (
            config.rooms + config.peers
        ):
            if (
                isinstance(result.payload, dict)
                and result.payload.get("type") == "chat"
            ):
                config = replace(config, peers=(*config.peers, target_channel))
            else:
                config = replace(config, rooms=(*config.rooms, target_channel))
        validate_payload(result, config)
        if not self._started:
            raise AdapterSendError("XMPP fake is not started")
        if "attachment" in result.payload:
            return await self._record_attachment(result)
        self.delivered_payloads.append(result)
        if len(self.delivered_payloads) > 1000:
            del self.delivered_payloads[:-1000]
        return AdapterHandoffResult(
            disposition="transport_handoff",
            confirmation_level="local_transport",
            native_message_id=f"fake-xmpp-{uuid4().hex}",
            native_channel_id=result.target_channel,
            note="SDK-free fake; no native delivery",
        )

    async def _record_attachment(self, result: RenderingResult) -> AdapterHandoffResult:
        """Load retained bytes through the seam without any network transfer.

        The fake exercises the same seam contract as the live adapter: an
        enabled seam must resolve the rendered content reference under one
        transfer permit and the policy deadline, retained bytes beyond the
        transfer budget fail permanently, and the recorded fact carries the
        measured retained size and the fake reference URL a recipient would
        have fetched. Only the network upload stays live-tier behavior.
        """
        from medre.core.ingress import (
            AttachmentContentUnavailableError,
            AttachmentTransferPermitTimeoutError,
        )

        ctx = self.ctx
        seam = ctx.attachments if ctx is not None else None
        if seam is None or not seam.policy.enabled:
            raise AdapterPermanentError(
                "XMPP attachment delivery requires enabled attachment policy"
            )
        descriptor = cast(Mapping[str, object], result.payload["attachment"])
        content_ref = cast(str, descriptor["content_ref"])
        permit_cm = seam.permits.acquire()
        held = False
        try:
            try:
                await permit_cm.__aenter__()
            except AttachmentTransferPermitTimeoutError as error:
                raise AdapterSendError("XMPP attachment transfer timed out") from error
            held = True
            read_task = asyncio.ensure_future(
                seam.content.load_for_event(result.event_id, content_ref)
            )
            try:
                stored = await asyncio.wait_for(
                    asyncio.shield(read_task),
                    seam.policy.transfer_timeout_seconds,
                )
            except TimeoutError:
                # Mirror the live adapter: the deadline cancels the waiter,
                # not the load, so the held permit transfers to a reaper
                # that releases it once the actual load stops.
                held = False
                self._reap_after_read(read_task, permit_cm)
                raise AdapterSendError("XMPP attachment transfer timed out") from None
            except asyncio.CancelledError:
                # A cancellation leaves the load running too: the permit
                # transfers exactly as on deadline, then propagates.
                held = False
                self._reap_after_read(read_task, permit_cm)
                raise
            except AttachmentContentUnavailableError:
                raise AdapterPermanentError(
                    "XMPP attachment content is not loadable"
                ) from None
            if stored.size_bytes > seam.policy.max_attachment_bytes:
                raise AdapterPermanentError(
                    "XMPP attachment exceeds the configured transfer budget"
                )
        finally:
            if held:
                await permit_cm.__aexit__(None, None, None)
        self.delivered_attachments.append(
            {
                "event_id": result.event_id,
                "target": result.target_channel,
                "content_ref": content_ref,
                "filename": descriptor.get("filename"),
                "mime_type": descriptor.get("mime_type"),
                "size_bytes": stored.size_bytes,
                "url": f"fake-xmpp-attachment:{content_ref}",
            }
        )
        if len(self.delivered_attachments) > 1000:
            del self.delivered_attachments[:-1000]
        # Record the handoff only after the seam leg succeeded, so a failed
        # or retried delivery never inflates the delivered diagnostics.
        self.delivered_payloads.append(result)
        if len(self.delivered_payloads) > 1000:
            del self.delivered_payloads[:-1000]
        return AdapterHandoffResult(
            disposition="transport_handoff",
            confirmation_level="local_transport",
            native_message_id=f"fake-xmpp-{uuid4().hex}",
            native_channel_id=result.target_channel,
            note="SDK-free fake; retained bytes resolved through the seam, no upload",
        )

    def diagnostics(self) -> dict[str, object]:
        """Expose retained health and explicit unknowns without native I/O."""
        return {
            **dict.fromkeys(sorted(COMMON_DIAGNOSTIC_KEYS)),
            "health": "healthy" if self._started else "unknown",
            "mode": "fake",
            "fake": True,
            "delivered": len(self.delivered_payloads),
            "started": self._started,
        }

    async def health_check(self) -> AdapterInfo:
        return AdapterInfo(
            self.adapter_id,
            self.platform,
            self.role,
            "0.4.0",
            self._capabilities,
            health="healthy" if self._started else "unknown",
        )

    def make_event(
        self,
        *,
        text: str,
        event_kind: str = "message.created",
        channel: str | None = None,
    ) -> CanonicalEvent:
        from dataclasses import replace

        import msgspec

        from .codec import XMPPCodec

        if event_kind not in {"message.created", "message.text"}:
            raise ValueError("XMPP fake source supports text messages")
        room = channel or self.config.rooms[0]
        config = replace(self.config, rooms=(*self.config.rooms, room))
        stanza = Element(
            f"{{{CLIENT}}}message",
            {"type": "groupchat", "from": f"{room}/alice", "id": uuid4().hex},
        )
        SubElement(stanza, f"{{{CLIENT}}}body").text = text
        event = XMPPCodec(config).decode(
            stanza,
            timestamp=self.ctx.clock() if self.ctx else datetime.now(timezone.utc),
        )
        if event is None:
            raise ValueError("Invalid fake XMPP message")
        return msgspec.structs.replace(event, event_kind=event_kind)
