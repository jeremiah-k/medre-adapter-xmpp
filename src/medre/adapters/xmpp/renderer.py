"""Plain-text compatibility rendering using MEDRE attribution and fallbacks."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from medre.adapters.metadata import project_source_fields
from medre.core.events.attachments import (
    ATTACHMENT_PAYLOAD_KEY,
    AttachmentDescriptorError,
    attachment_descriptor_from_event_payload,
)
from medre.core.events.canonical import CanonicalEvent
from medre.core.events.text import StyledText, TextSpan, select_message_body
from medre.core.rendering.attribution import (
    RelayAttribution,
    format_checked_relay_prefix,
    format_default_relay_prefix,
    resolve_relay_attribution,
)
from medre.core.rendering.bridge_context import build_bridge_context
from medre.core.rendering.relations import (
    compose_relation_text,
    destination_native_message_id,
)
from medre.core.rendering.renderer import RenderingContext, RenderingResult

from .bridge_context import encode_context
from .config import XMPPConfig, plain_text
from .styling import from_text, to_text


class XMPPRenderer:
    name = "xmpp"

    def __init__(
        self,
        configs: Mapping[str, XMPPConfig],
        source_attribution: Mapping[str, Any] | None = None,
    ) -> None:
        self.configs = dict(configs)
        self.source_attribution = dict(source_attribution or {})

    def can_render(self, event: CanonicalEvent, ctx: RenderingContext) -> bool:
        if not (
            ctx.target_platform == "xmpp"
            and ctx.target_adapter in self.configs
            and ctx.delivery_strategy != "skip"
        ):
            return False
        if event.event_kind in {"message.created", "message.text"}:
            return True
        if event.event_kind == "message.file":
            # Only retained content can travel: an unavailable descriptor has
            # no bytes, and a degraded text rendering would invent a body.
            return (
                ctx.delivery_strategy == "direct"
                and self._retained_descriptor(event) is not None
            )
        return ctx.delivery_strategy == "fallback_text" and bool(event.relations)

    def _relay_attribution(
        self, event: CanonicalEvent, ctx: RenderingContext
    ) -> RelayAttribution:
        """Resolve the shared relay attribution facts for one rendered event."""
        attr_config = self.source_attribution.get(event.source_adapter)
        native = dict(event.metadata.native.data) if event.metadata.native else {}
        projected = project_source_fields(
            native,
            source_adapter=event.source_adapter,
            source_transport_id=event.source_transport_id,
            platform_hint=getattr(attr_config, "platform", None),
        )
        return resolve_relay_attribution(
            event,
            source_origin_label=ctx.source_origin_label,
            configured_origin_label=getattr(attr_config, "origin_label", None),
            source_attribution=ctx.source_attribution,
            projected_fields=projected,
        )

    @staticmethod
    def _retained_descriptor(event: CanonicalEvent):
        """Return the event's descriptor when it references retained bytes."""
        try:
            descriptor = attachment_descriptor_from_event_payload(event.payload)
        except AttachmentDescriptorError:
            return None
        return descriptor if descriptor is not None and descriptor.retained else None

    async def render(
        self, event: CanonicalEvent, ctx: RenderingContext
    ) -> RenderingResult:
        """Render readable attribution and independent bounded source claims for XMPP."""
        if not self.can_render(event, ctx):
            raise ValueError("Unsupported XMPP rendering target or strategy")
        config = self.configs[ctx.target_adapter]
        if (
            ctx.target_destination is not None
            and ctx.target_destination.kind != "channel"
        ):
            raise ValueError("XMPP rendering requires a configured bare JID channel")
        message_type = config.message_type(ctx.target_channel)
        if event.event_kind == "message.file":
            return self._render_file(event, ctx, config, message_type)
        text = select_message_body(event.payload)
        reply_relations = [
            rel for rel in event.relations if rel.relation_type == "reply"
        ]
        reply_id = None
        if ctx.delivery_strategy == "direct" and len(reply_relations) == 1:
            candidate = destination_native_message_id(
                reply_relations[0], ctx.target_adapter, ctx.target_channel
            )
            if (
                candidate is not None
                and plain_text(candidate)
                and len(candidate.encode("utf-8")) <= 1024
            ):
                reply_id = candidate
        fallback = ctx.delivery_strategy == "fallback_text" or (
            bool(reply_relations) and reply_id is None
        )
        value = StyledText.from_payload(event.payload)
        if event.relations:
            represented = (
                (reply_relations[0],) if reply_id is not None and not fallback else ()
            )
            degraded = compose_relation_text(event, text, represented=represented)
            if degraded != text:
                if (
                    event.event_kind not in {"message.reacted", "message.deleted"}
                    and text
                    and degraded.endswith(" " + text)
                ):
                    offset = len(degraded) - len(text)
                    try:
                        value = StyledText(
                            degraded,
                            tuple(
                                TextSpan(
                                    s.start + offset, s.end + offset, s.style, s.href
                                )
                                for s in value.spans
                            ),
                        )
                    except ValueError:
                        value = StyledText(degraded)
                else:
                    value = StyledText(degraded)
                text = degraded
        if not text.strip():
            raise ValueError("XMPP message body must not be empty")
        attr = self._relay_attribution(event, ctx)
        prefix_template = config.relay_prefix
        if prefix_template is None:
            prefix = format_default_relay_prefix(attr, target_platform="xmpp")
        else:
            prefix = format_checked_relay_prefix(prefix_template, attr)
        if prefix.formatting_error:
            raise ValueError("Invalid XMPP relay prefix template")
        plain = prefix.rendered_prefix + value.body
        offset = len(prefix.rendered_prefix)
        try:
            prefixed = StyledText(
                plain,
                tuple(
                    TextSpan(
                        span.start + offset, span.end + offset, span.style, span.href
                    )
                    for span in value.spans
                ),
            )
        except ValueError:
            prefixed = StyledText(plain)
        text, unstyled = to_text(prefixed)
        if not text.strip() or not plain_text(text):
            raise ValueError("XMPP message requires non-empty XML text")
        # Fail rather than silently cut an identity prefix or message content.
        limits = [config.max_text_bytes]
        if ctx.max_text_bytes is not None:
            limits.append(ctx.max_text_bytes)
        if len(text.encode("utf-8")) > min(limits) or (
            ctx.max_text_chars is not None and len(text) > ctx.max_text_chars
        ):
            text, unstyled = plain, True
        if len(text.encode("utf-8")) > min(limits) or (
            ctx.max_text_chars is not None and len(text) > ctx.max_text_chars
        ):
            raise ValueError("Rendered XMPP text exceeds the destination budget")
        payload: dict[str, object] = {
            "body": text,
            "to": ctx.target_channel,
            "type": message_type,
        }
        if unstyled:
            payload["unstyled"] = "true"
        if config.metadata_embedding:
            context = encode_context(
                build_bridge_context(event, attr, include_relations=not fallback)
            )
            if context is not None:
                payload["bridge_context"] = context
        if reply_id is not None:
            payload["reply_id"] = reply_id
            original = reply_relations[0].fallback_text
            quote = (
                "\n".join("> " + line for line in original.splitlines()) + "\n"
                if original
                else "> Reply\n"
            )
            quoted = quote + text
            if len(quoted.encode("utf-8")) <= min(limits) and (
                ctx.max_text_chars is None or len(quoted) <= ctx.max_text_chars
            ):
                # A native reply quote is presentation too. Preserve body
                # styling only if the quote introduces exactly one quote span.
                if not unstyled:
                    wire = from_text(text)
                    try:
                        expected = StyledText(
                            quoted,
                            (TextSpan(0, len(quote) - 1, "quote"),)
                            + tuple(
                                TextSpan(
                                    span.start + len(quote),
                                    span.end + len(quote),
                                    span.style,
                                    span.href,
                                )
                                for span in wire.spans
                            ),
                        )
                        unstyled = from_text(quoted) != expected
                    except ValueError:
                        unstyled = True
                if unstyled:
                    quoted = quote + plain
                    payload["unstyled"] = "true"
                payload["body"] = quoted
                payload["reply_fallback"] = quote
        return RenderingResult(
            event_id=event.event_id,
            target_adapter=ctx.target_adapter,
            target_channel=ctx.target_channel,
            payload=payload,
            metadata={
                "xmpp": {
                    "format": "plain" if unstyled else "xep-0393",
                    "attribution": "relay",
                },
                **(
                    {
                        "relay_prefix_template": prefix.template_used,
                        "relay_prefix_rendered": prefix.rendered_prefix,
                        "relay_prefix_variables_used": prefix.variables_used,
                        "relay_prefix_missing_variables": prefix.missing_variables,
                        "relay_prefix_unknown_variables": prefix.unknown_variables,
                        "relay_prefix_formatting_error": prefix.formatting_error,
                    }
                    if prefix.template_used
                    else {}
                ),
            },
            fallback_applied=(
                (
                    "strategy_fallback_text"
                    if ctx.delivery_strategy == "fallback_text"
                    else "relation_reply"
                )
                if fallback
                else None
            ),
        )

    def _render_file(
        self,
        event: CanonicalEvent,
        ctx: RenderingContext,
        config: XMPPConfig,
        message_type: str,
    ) -> RenderingResult:
        """Render one retained attachment as an upload reference payload.

        The wire URL exists only after the upload completes inside the
        adapter's delivery, so the payload carries the retained content
        reference and descriptor facts without a body.
        """
        descriptor = self._retained_descriptor(event)
        if descriptor is None:
            raise ValueError("XMPP attachment rendering requires retained content")
        attachment: dict[str, object] = {"content_ref": descriptor.content_ref}
        if descriptor.filename is not None:
            attachment["filename"] = descriptor.filename
        if descriptor.mime_type is not None:
            attachment["mime_type"] = descriptor.mime_type
        payload: dict[str, object] = {
            "to": ctx.target_channel,
            "type": message_type,
            ATTACHMENT_PAYLOAD_KEY: attachment,
        }
        if config.metadata_embedding:
            # The same bounded claims the text path embeds, without a quote
            # span: file payloads carry no degraded relations to disclaim.
            context = encode_context(
                build_bridge_context(event, self._relay_attribution(event, ctx))
            )
            if context is not None:
                payload["bridge_context"] = context
        return RenderingResult(
            event_id=event.event_id,
            target_adapter=ctx.target_adapter,
            target_channel=ctx.target_channel,
            payload=payload,
            metadata={"xmpp": {"format": "http-upload-reference"}},
        )


def build_renderer(
    *,
    runtime_configs: Mapping[str, Any],
    all_runtime_configs: Mapping[str, Any],
    source_attribution: Mapping[str, Any],
) -> XMPPRenderer | None:
    del all_runtime_configs
    configs = {
        rtc.adapter_id: rtc.config
        for rtc in runtime_configs.values()
        if rtc.enabled and rtc.config is not None
    }
    return XMPPRenderer(configs, source_attribution) if configs else None
