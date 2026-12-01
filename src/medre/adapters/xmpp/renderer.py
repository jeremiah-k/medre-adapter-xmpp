"""Plain-text compatibility rendering using MEDRE attribution and fallbacks."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from medre.adapters.metadata import project_source_fields
from medre.core.events.canonical import CanonicalEvent
from medre.core.events.text import StyledText, TextSpan, select_message_body
from medre.core.rendering.attribution import (
    RelayAttribution,
    format_checked_relay_prefix,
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

# Origin codes by source platform. The tag names the ORIGIN transport of
# a relayed message: ``[MA]`` marks a Matrix source even on an XMPP
# target.
_ORIGIN_CODES: dict[str, str] = {
    "matrix": "MA",
    "bitchat": "BC",
    "telegram": "TG",
    "discord": "DS",
    "meshcore": "MC",
    "meshtastic": "MT",
    "lxmf": "LX",
    "xmpp": "XM",
    "simplexchat": "SC",
    "chatmail": "CM",
}


def _sender_fallback_label(attr: RelayAttribution, event: CanonicalEvent) -> str:
    """Resolve the most human sender label available, never non-printable."""
    sender = (
        attr.source_sender_label
        or attr.source_sender_short_label
        or attr.source_sender_id
        or event.source_transport_id
        or event.source_adapter
    )
    if not sender.isprintable():
        sender = (
            attr.source_sender_id or event.source_transport_id or event.source_adapter
        )
    return sender


def _composed_default_template(attr: RelayAttribution) -> str:
    """Pick the default attribution template from projected origin data.

    Foreign sources carry the origin-code tag and the ``/{origin_label}``
    segment when a label resolved; the same transport and unknown origins
    render the untagged sender.
    """
    platform = attr.source_platform
    code = _ORIGIN_CODES.get(platform) if platform is not None else None
    if code is None or platform == "xmpp":
        return "{sender}: "
    if attr.source_origin_label:
        return f"[{code}] {{sender}}/{{origin_label}}: "
    return f"[{code}] {{sender}}: "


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
        return (
            ctx.target_platform == "xmpp"
            and ctx.target_adapter in self.configs
            and ctx.delivery_strategy != "skip"
            and (
                event.event_kind in {"message.created", "message.text"}
                or (ctx.delivery_strategy == "fallback_text" and bool(event.relations))
            )
        )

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
        attr_config = self.source_attribution.get(event.source_adapter)
        native = dict(event.metadata.native.data) if event.metadata.native else {}
        projected = project_source_fields(
            native,
            source_adapter=event.source_adapter,
            source_transport_id=event.source_transport_id,
            platform_hint=getattr(attr_config, "platform", None),
        )
        attr = resolve_relay_attribution(
            event,
            source_origin_label=ctx.source_origin_label,
            configured_origin_label=getattr(attr_config, "origin_label", None),
            source_attribution=ctx.source_attribution,
            projected_fields=projected,
        )
        prefix_template = config.relay_prefix
        if prefix_template is None:
            sender = _sender_fallback_label(attr, event)
            attr = replace(attr, source_sender_label=sender)
            prefix_template = _composed_default_template(attr)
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
                    if prefix_template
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
