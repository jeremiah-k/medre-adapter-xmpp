"""Lifecycle and delivery through one session, without transport presentation."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, cast

from medre.core.contracts.adapter import (
    AdapterCapabilities,
    AdapterContext,
    AdapterContract,
    AdapterHandoffResult,
    AdapterInfo,
    AdapterPermanentError,
    AdapterRole,
    AdapterSendError,
)
from medre.core.contracts.typing import TypingActivity, TypingUpdate
from medre.core.events.attachments import CONTENT_REF_PATTERN
from medre.core.ingress import (
    AttachmentContentUnavailableError,
    AttachmentTransferPermitTimeoutError,
    InboundAttachmentContent,
)
from medre.core.rendering.renderer import RenderingResult
from medre.core.supervision.diagnostic_contract import COMMON_DIAGNOSTIC_KEYS

from .bridge_context import decode_context
from .codec import (
    InboundStanza,
    XMPPCodec,
    attachment_url_from_event,
    with_unavailable_attachment,
)
from .config import XMPPConfig, plain_text
from .startup_info import build_startup_info
from .transfer import (
    MAX_ATTACHMENT_FILENAME_BYTES,
    AttachmentTransferError,
    fetch_attachment_bytes,
)

if TYPE_CHECKING:
    from medre.core.events.canonical import CanonicalEvent

    from .session import XMPPSession


async def _release_after_read(
    read_task: "asyncio.Future[object]",
    permit_cm: object,
) -> None:
    """Release one transfer permit only after its stalled read stops.

    Cancelling the waiter does not stop an already-running load, so the
    deadline error returns immediately while this reaper keeps the permit
    held until the actual read finishes. The concurrency limit therefore
    still counts the read that is still running, and no replacement read
    can start in its place.
    """
    try:
        await read_task
    except Exception:  # nosec B110 - the stalled result is discarded
        pass
    finally:
        await permit_cm.__aexit__(None, None, None)


CAPABILITIES = AdapterCapabilities(
    text=True,
    title=False,
    replies="native",
    threads="fallback",
    reactions="unsupported",
    edits="unsupported",
    deletes="unsupported",
    attachments=True,
    metadata_fields=True,
    store_and_forward=False,
    direct_messages=True,
    channels=True,
    identity_encryption=False,
    presence=False,
    typing=True,
    topic_rooms=True,
    mesh_routing=False,
    priority_delivery=False,
)


def _validate_attachment(payload: Mapping[str, object]) -> None:
    """Refuse attachment references that are not bounded retained content."""
    descriptor = payload["attachment"]
    if not isinstance(descriptor, Mapping):
        raise AdapterPermanentError("Invalid rendered XMPP attachment reference")
    if set(descriptor) - {"content_ref", "filename", "mime_type"}:
        raise AdapterPermanentError("Invalid rendered XMPP attachment reference")
    if (
        "bridge_context" in payload
        and decode_context(payload["bridge_context"]) is None
    ):
        raise AdapterPermanentError("Invalid rendered XMPP relay context")
    content_ref = descriptor.get("content_ref")
    if (
        not isinstance(content_ref, str)
        or CONTENT_REF_PATTERN.fullmatch(content_ref) is None
    ):
        raise AdapterPermanentError("Invalid rendered XMPP attachment reference")
    for name in ("filename", "mime_type"):
        value = descriptor.get(name)
        if value is None:
            continue
        if (
            not isinstance(value, str)
            or not value.strip()
            or not plain_text(value)
            or len(value.encode("utf-8")) > MAX_ATTACHMENT_FILENAME_BYTES
        ):
            raise AdapterPermanentError("Invalid rendered XMPP attachment reference")


def validate_payload(
    result: RenderingResult, config: XMPPConfig
) -> Mapping[str, object]:
    """Refuse misaddressed or malformed output before touching a socket."""
    payload = result.payload
    if result.target_adapter != config.adapter_id or not isinstance(payload, Mapping):
        raise AdapterPermanentError("Invalid XMPP delivery target or payload")
    try:
        message_type = config.message_type(result.target_channel)
    except ValueError:
        raise AdapterPermanentError("Unconfigured XMPP destination") from None
    if "attachment" in payload:
        if set(payload) - {"to", "type", "attachment", "bridge_context"}:
            raise AdapterPermanentError("Unknown rendered XMPP payload fields")
        _validate_attachment(payload)
        if (
            payload.get("to") != result.target_channel
            or payload.get("type") != message_type
        ):
            raise AdapterPermanentError("Invalid rendered XMPP addressing or body")
        return payload
    if set(payload) - {
        "to",
        "type",
        "body",
        "reply_id",
        "reply_fallback",
        "unstyled",
        "bridge_context",
    }:
        raise AdapterPermanentError("Unknown rendered XMPP payload fields")
    if (
        "bridge_context" in payload
        and decode_context(payload["bridge_context"]) is None
    ):
        raise AdapterPermanentError("Invalid rendered XMPP relay context")
    if "unstyled" in payload and payload["unstyled"] != "true":
        raise AdapterPermanentError("Invalid XMPP styling control")
    reply = payload.get("reply_id")
    quote = payload.get("reply_fallback")
    if reply is not None and (
        not isinstance(reply, str)
        or not reply.strip()
        or not plain_text(reply)
        or len(reply.encode("utf-8")) > 1024
    ):
        raise AdapterPermanentError("Invalid rendered XMPP reply reference")
    if "reply_id" in payload and reply is None:
        raise AdapterPermanentError("Invalid rendered XMPP reply reference")
    body = payload.get("body")
    if "reply_fallback" in payload and (
        reply is None
        or not isinstance(quote, str)
        or not quote
        or not isinstance(body, str)
        or not body.startswith(quote)
        or len(quote) >= len(body)
    ):
        raise AdapterPermanentError("Invalid rendered XMPP reply fallback")
    if (
        payload.get("to") != result.target_channel
        or payload.get("type") != message_type
        or not isinstance(body, str)
        or not plain_text(body)
        or not body.strip()
        or len(body.encode("utf-8")) > config.max_text_bytes
    ):
        raise AdapterPermanentError("Invalid rendered XMPP addressing or body")
    # Validation boundary: to/type equality plus the str body check above
    # pin the three fields the transport consumes to text.
    return payload


class XMPPAdapter(AdapterContract):
    platform = "xmpp"
    role = AdapterRole.HYBRID

    def __init__(
        self,
        config: XMPPConfig,
        *,
        session_factory: Callable[..., XMPPSession] | None = None,
        fetcher: Callable[..., Awaitable[bytes]] | None = None,
    ) -> None:
        super().__init__()
        self.config = config.validate()
        self.adapter_id = config.adapter_id
        self._capabilities = replace(CAPABILITIES, max_text_bytes=config.max_text_bytes)
        self.codec = XMPPCodec(config)
        self.ctx: AdapterContext | None = None
        self.session: XMPPSession | None = None
        self._session_factory = session_factory
        self._fetch = fetcher or fetch_attachment_bytes
        self._health_epoch = 0
        self._health_active = False
        self._reported_health: str | None = None
        self._stalled_transfers: set[asyncio.Task[None]] = set()

    async def start(self, ctx: AdapterContext) -> None:
        if self.session is not None:
            raise RuntimeError("XMPP adapter is started")
        from .session import XMPPSession

        self._health_epoch += 1
        self._reported_health = None
        epoch = self._health_epoch
        self.ctx = ctx
        self._mark_started(ctx)
        options = (
            {"typing_receive": self._receive_typing}
            if ctx.publish_typing is not None
            else {}
        )
        factory: Callable[..., XMPPSession] = self._session_factory or XMPPSession
        self.session = factory(self.config, self._receive, **options)
        if isinstance(self.session, XMPPSession):
            self.session.set_health_callback(lambda: self._report_native_health(epoch))
        session = self.session
        try:
            await session.start()
            self._health_active = True
            self._report_native_health(epoch)
        except BaseException:
            try:
                await session.stop()
            except Exception:
                ctx.logger.warning(
                    "XMPP startup cleanup retains unfinished native work"
                )
            else:
                if self.session is session:
                    self.session = None
            raise

    async def _receive(self, packet: InboundStanza) -> None:
        ctx = self.ctx
        if ctx is None:
            return
        event = self.codec.decode(
            packet.stanza,
            timestamp=ctx.clock(),
            trusted_rooms=packet.trusted_rooms,
            transport_encrypted=packet.transport_encrypted,
        )
        if event is None:
            return
        url = attachment_url_from_event(
            event, allowed_hosts=frozenset(self.config.allowed_attachment_hosts)
        )
        if url is not None:
            await self._admit_attachment(event, url)
        else:
            await self.publish_inbound(event)

    async def _admit_attachment(self, event: "CanonicalEvent", url: str) -> None:
        """Fetch a referenced file under seam budgets and admit it durably.

        Without an enabled seam the reference admits as an explicit
        ``policy_disabled`` descriptor; a refused or failed transfer
        degrades the event to the matching unavailable descriptor and
        never blocks the ingress queue on the source's behalf.
        """
        ctx = self.ctx
        if ctx is None:
            return
        seam = ctx.attachments
        if seam is None or not seam.policy.enabled:
            await self._admit_unavailable(event, "policy_disabled")
            return
        try:
            async with seam.permits.acquire():
                async with asyncio.timeout(seam.policy.transfer_timeout_seconds):
                    data = await self._fetch(
                        url,
                        max_bytes=seam.policy.max_attachment_bytes,
                        allowed_hosts=frozenset(self.config.allowed_attachment_hosts),
                    )
        except asyncio.CancelledError:
            raise
        except AttachmentTransferError as error:
            await self._admit_unavailable(event, error.reason)
            return
        except Exception as error:
            ctx.logger.warning(
                "XMPP attachment fetch failed (%s)", type(error).__name__
            )
            await self._admit_unavailable(event, "fetch_exhausted")
            return
        await self.admit_inbound(
            event, "live", attachment=InboundAttachmentContent(data=data)
        )

    async def _admit_unavailable(self, event: "CanonicalEvent", reason: str) -> None:
        """Admit one file event whose bytes were not fetched.

        Covers refused or failed transfers and the policy-disabled seam
        alike. The descriptor is rewritten to the matching unavailable
        form before the write: descriptor-only admission refuses declared
        and retained descriptors alike.
        """
        ctx = self.ctx
        unavailable = with_unavailable_attachment(event, reason)
        if ctx is not None and ctx.admit_inbound is not None:
            await self.admit_inbound(unavailable, "live")
        else:
            await self.publish_inbound(unavailable)

    def _reap_after_read(
        self, read_task: "asyncio.Future[object]", permit_cm: object
    ) -> None:
        """Hand one held permit to a reaper until the actual read stops."""
        reaper = asyncio.ensure_future(_release_after_read(read_task, permit_cm))
        reaper.add_done_callback(self._stalled_transfers.discard)
        self._stalled_transfers.add(reaper)

    async def _receive_typing(self, activity: TypingActivity) -> None:
        """Publish live optional state through the source-bound transient sink."""
        if self.ctx is not None and self.ctx.publish_typing is not None:
            await self.ctx.publish_typing(activity)

    async def send_typing(self, update: TypingUpdate) -> None:
        """Use the session-owned native port without message rendering or receipts."""
        if self.session is None or update.target.adapter_id != self.adapter_id:
            raise AdapterSendError("XMPP typing session or adapter is not available")
        self.config.message_type(update.target.channel_id)
        await self.session.send_typing(update)

    async def stop(self, timeout: float = 5.0) -> None:
        from .session import validate_stop_timeout

        validate_stop_timeout(timeout)
        self._health_active = False
        self._health_epoch += 1
        self._reported_health = None
        if self.session is not None:
            # Keep the native owner reachable when stop reports an unfinished
            # task. A later stop must be able to retry; start stays fenced.
            session = self.session
            await session.stop(timeout=timeout)
            if self.session is session:
                self.session = None

    async def deliver(self, result: RenderingResult) -> AdapterHandoffResult:
        payload = validate_payload(result, self.config)
        if self.session is None:
            raise AdapterSendError("XMPP adapter is not started")
        if "attachment" in payload:
            native_id = await self._deliver_attachment(result, payload)
            return AdapterHandoffResult(
                disposition="transport_handoff",
                confirmation_level="local_transport",
                native_message_id=native_id,
                native_channel_id=result.target_channel,
                note=(
                    "Uploaded through the XMPP HTTP upload service and "
                    "referenced out of band; recipient retrieval is unconfirmed"
                ),
            )
        native_id = await self.session.send(cast(Mapping[str, str], payload))
        return AdapterHandoffResult(
            disposition="transport_handoff",
            confirmation_level="local_transport",
            native_message_id=native_id,
            native_channel_id=result.target_channel,
            note="XML written to the local TLS transport; recipient delivery is unconfirmed",
        )

    async def _deliver_attachment(
        self, result: RenderingResult, payload: Mapping[str, object]
    ) -> str | None:
        """Load retained bytes through the seam and reference them natively.

        The seam policy owns the deadline, the transfer permit and the byte
        budget for both the retained-content load and the HTTP upload; the
        XMPP visible surface stays the referenced URL in one message.
        """
        ctx = self.ctx
        seam = ctx.attachments if ctx is not None else None
        if seam is None or not seam.policy.enabled:
            raise AdapterPermanentError(
                "XMPP attachment delivery requires enabled attachment policy"
            )
        # One read of the transport owner before the first await: stop() may
        # retire the session while this delivery is suspended, and the send
        # must keep addressing the session it started with.
        session = self.session
        if session is None:
            raise AdapterSendError("XMPP adapter is not started")
        descriptor = cast(Mapping[str, object], payload["attachment"])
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
                # The deadline cancels the waiter, not the load: hand the
                # held permit to a reaper that releases it once the actual
                # load stops, so the cap keeps counting the stalled transfer.
                held = False
                self._reap_after_read(read_task, permit_cm)
                raise AdapterSendError("XMPP attachment transfer timed out") from None
            except asyncio.CancelledError:
                # A shutdown cancellation also leaves the load running:
                # hand it the permit exactly as on deadline, then propagate.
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
            try:
                url = await asyncio.wait_for(
                    session.upload_file(
                        stored.data,
                        filename=cast(str | None, descriptor.get("filename")),
                        mime_type=cast(str | None, descriptor.get("mime_type")),
                    ),
                    seam.policy.transfer_timeout_seconds,
                )
            except TimeoutError as error:
                raise AdapterSendError("XMPP attachment transfer timed out") from error
        finally:
            if held:
                await permit_cm.__aexit__(None, None, None)
        return await session.send_file(
            cast(str, payload["to"]),
            cast(str, payload["type"]),
            url,
            bridge_context=payload.get("bridge_context"),
        )

    def startup_info(self) -> dict[str, object]:
        """Facts the adapter already holds, for core's startup block.

        Core duck-types this callable at the ready transition and renders
        the returned scalar facts; display ordering and caps are core's
        business.  Pure read: no stanza, disco, or DNS I/O, no resource
        acquisition, no session mutation — the facts are the configured
        account JID and optional connection override, safe to call from
        any worker thread.  Server software is knowable only through a
        disco network probe and is never reported; facts that are not
        held (no configured JID, no host/port override) are omitted
        rather than probed.  Startup info never gates, blocks, or
        delays the native session.
        """
        return build_startup_info(self.config)

    def diagnostics(self) -> dict[str, object]:
        """Expose bounded-admission and recovery evidence without credentials."""
        session = self.session
        return {
            **dict.fromkeys(sorted(COMMON_DIAGNOSTIC_KEYS)),
            "health": session.state if session else "unknown",
            "mode": "live",
            "state": session.state if session else "unknown",
            "dropped_inbound": session.dropped_inbound if session else 0,
            "failed_inbound": session.failed_inbound if session else 0,
            "reconnects": session.reconnects if session else 0,
        }

    def _report_native_health(self, epoch: int) -> None:
        """Report this lifetime's native state; diagnostics cannot control reconnection."""
        if not self._health_active or epoch != self._health_epoch or self.ctx is None:
            return
        info = self._health_info()
        report = getattr(self.ctx, "report_health", None)
        if (
            info.health not in {"healthy", "degraded", "failed"}
            or report is None
            or self._reported_health == info.health
        ):
            return
        try:
            report(info)
            self._reported_health = info.health
        except Exception as exc:
            self.ctx.logger.warning(
                "XMPP health notification failed (%s)", type(exc).__name__
            )

    async def health_check(self) -> AdapterInfo:
        """Read authenticated connection and room readiness without native requests."""
        return self._health_info()

    def _health_info(self) -> AdapterInfo:
        """Share the native session observation between probes and notifications."""
        state = self.session.state if self.session else "unknown"
        return AdapterInfo(
            self.adapter_id,
            self.platform,
            self.role,
            "0.4.0",
            self._capabilities,
            health=state,
        )
