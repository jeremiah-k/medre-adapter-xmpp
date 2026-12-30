"""Live text stanza decoding with explicit conversation and identity scopes."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from xml.etree.ElementTree import Element

from medre.core.events.attachments import (
    ATTACHMENT_PAYLOAD_KEY,
    AttachmentDescriptor,
    declared_descriptor_from_event_payload,
)
from medre.core.events.canonical import CanonicalEvent, EventRelation, NativeRef
from medre.core.events.metadata import EventMetadata, NativeMetadata, TransportMetadata

from .bridge_context import extract_context
from .config import XMPPConfig, bare_jid, plain_text
from .styling import NAMESPACE, from_text
from .transfer import parse_attachment_url

CLIENT = "jabber:client"
OOB_NAMESPACE = "jabber:x:oob"
# Mutations require ownership and target binding. Never relay their bodies as
# fresh text messages merely because a peer includes a compatibility body.
# XEP-0424 retraction tombstones (including XEP-0425 moderation metadata) are
# past-tense retraction markers in both namespace versions.
MUTATIONS = frozenset(
    {
        "{urn:xmpp:message-correct:0}replace",
        "{urn:xmpp:message-retract:0}retract",
        "{urn:xmpp:message-retract:0}retracted",
        "{urn:xmpp:message-retract:1}retract",
        "{urn:xmpp:message-retract:1}retracted",
        "{urn:xmpp:fasten:0}apply-to",
        "{urn:xmpp:reactions:0}reactions",
    }
)


def room_stanza_id(stanza: Element, room: str) -> str | None:
    """Accept only an unambiguous ID assigned by the discovered room itself."""
    found = None
    for entry in stanza.findall("{urn:xmpp:sid:0}stanza-id"):
        if entry.get("by") != room:
            continue
        value = entry.get("id", "")
        if not value.strip() or len(value.encode("utf-8")) > 1024:
            return None
        if found is not None and found != value:
            return None
        found = value
    return found


def reply_fallback(stanza: Element, body: Element, text: str) -> tuple[str, str | None]:
    """Remove one valid reply fallback range using Unicode code-point offsets."""
    indicators = [
        entry
        for entry in stanza.findall("{urn:xmpp:fallback:0}fallback")
        if entry.get("for") == "urn:xmpp:reply:0"
    ]
    if len(indicators) != 1:
        return text, None
    ranges = indicators[0].findall("{urn:xmpp:fallback:0}body")
    if not list(indicators[0]):
        return "", text
    if len(ranges) != 1:
        return text, None
    entry = ranges[0]
    language = "{http://www.w3.org/XML/1998/namespace}lang"
    if entry.get(language) != body.get(language):
        return text, None
    if "start" not in entry.attrib and "end" not in entry.attrib:
        return "", text
    start, end = entry.get("start", ""), entry.get("end", "")
    if (
        not start.isascii()
        or not start.isdecimal()
        or not end.isascii()
        or not end.isdecimal()
    ):
        return text, None
    if len(start) > 10 or len(end) > 10:
        return text, None
    first, last = int(start), int(end)
    if not 0 <= first < last <= len(text):
        return text, None
    quote = "\n".join(line.removeprefix("> ") for line in text[first:last].splitlines())
    return text[:first] + text[last:], quote or None


def oob_attachment_url(
    stanza: Element, *, allowed_hosts: frozenset[str] = frozenset()
) -> str | None:
    """Return the single bounded HTTP(S) reference an XEP-0066 stanza carries.

    Ambiguous or malformed references yield ``None`` so ordinary message
    rules apply: one ``<x/>`` element with exactly one childless ``<url/>``
    whose text parses as an attachment candidate.
    """
    references = stanza.findall(f"{{{OOB_NAMESPACE}}}x")
    if len(references) != 1:
        return None
    urls = references[0].findall(f"{{{OOB_NAMESPACE}}}url")
    if len(urls) != 1 or list(urls[0]):
        return None
    raw = urls[0].text
    if not isinstance(raw, str) or not raw.strip():
        return None
    return (
        raw.strip()
        if parse_attachment_url(raw, allowed_hosts=allowed_hosts) is not None
        else None
    )


def attachment_url_from_event(
    event: CanonicalEvent, *, allowed_hosts: frozenset[str] = frozenset()
) -> str | None:
    """Read the bounded attachment reference a decoded file event carries."""
    native = event.metadata.native.data if event.metadata.native else {}
    xmpp = native.get("xmpp") if isinstance(native, dict) else None
    if not isinstance(xmpp, dict):
        return None
    url = xmpp.get("attachment_url")
    return (
        url
        if isinstance(url, str)
        and parse_attachment_url(url, allowed_hosts=allowed_hosts) is not None
        else None
    )


def with_unavailable_attachment(event: CanonicalEvent, reason: str) -> CanonicalEvent:
    """Rewrite a decoded file event's declared descriptor as unavailable."""
    import msgspec

    descriptor = declared_descriptor_from_event_payload(event.payload)
    if descriptor is None:
        return event
    payload = dict(event.payload)
    payload[ATTACHMENT_PAYLOAD_KEY] = descriptor.with_unavailable(reason).to_payload()
    return msgspec.structs.replace(event, payload=payload)


@dataclass(frozen=True, slots=True)
class InboundStanza:
    """Native XML and the discovery evidence of its receiving connection."""

    stanza: Element
    trusted_rooms: frozenset[str] = frozenset()
    transport_encrypted: bool = False


class XMPPCodec:
    def __init__(self, config: XMPPConfig) -> None:
        self.config = config

    def decode(
        self,
        stanza: Element,
        *,
        timestamp: datetime,
        trusted_rooms: frozenset[str] = frozenset(),
        transport_encrypted: bool = False,
    ) -> CanonicalEvent | None:
        """Map direct and MUC messages; controls, history and echoes yield None."""
        if stanza.tag != f"{{{CLIENT}}}message":
            return None
        kind = stanza.get("type", "normal")
        if kind not in {"chat", "normal", "groupchat"}:
            return None
        if any(child.tag in MUTATIONS for child in stanza):
            return None
        if (
            stanza.find("{urn:xmpp:delay}delay") is not None
            or stanza.find("{jabber:x:delay}x") is not None
        ):
            return None
        sender = stanza.get("from", "")
        sender_scope = sender
        sender_bare, _, nickname = sender.partition("/")
        try:
            bare_jid(sender_bare)
        except ValueError:
            return None
        if sender_bare == self.config.jid.split("/", 1)[0]:
            return None
        if kind == "groupchat":
            if (
                sender_bare not in self.config.rooms
                or not nickname
                or nickname == self.config.nickname
            ):
                return None
        else:
            if sender_bare not in self.config.peers:
                return None
            # Bare JIDs retain a single conversation across changing resources.
            sender = sender_bare
            nickname = ""
        # An out-of-band file reference decides the event kind before body
        # rules: its caption body, when present, is never relayed as text.
        allowed_hosts = frozenset(self.config.allowed_attachment_hosts)
        oob_url = oob_attachment_url(stanza, allowed_hosts=allowed_hosts)
        candidate = (
            parse_attachment_url(oob_url, allowed_hosts=allowed_hosts)
            if oob_url is not None
            else None
        )
        bodies = [child for child in stanza if child.tag == f"{{{CLIENT}}}body"]
        # Prefer an unqualified body over an arbitrary translated alternative.
        body = next(
            (
                child
                for child in bodies
                if "{http://www.w3.org/XML/1998/namespace}lang" not in child.attrib
            ),
            bodies[0] if bodies else None,
        )
        if oob_url is not None:
            text = None
        elif body is None or list(body):
            return None
        else:
            text = body.text or ""
            if (
                not text.strip()
                or not plain_text(text)
                or len(text.encode("utf-8")) > self.config.max_text_bytes
            ):
                return None
        native_id = stanza.get("id") or None
        if native_id and (
            len(native_id.encode("utf-8")) > 1024 or not native_id.strip()
        ):
            return None
        conversation = sender_bare
        # MUC reply IDs (XEP-0461) refer to room-issued stanza IDs
        # (XEP-0359), not the sender's message id attribute. Preserve the
        # latter in metadata for diagnostics and older servers without SIDs.
        room_id = None
        if kind == "groupchat" and conversation in trusted_rooms:
            room_id = room_stanza_id(stanza, conversation)
            if room_id is None and any(
                entry.get("by") == conversation
                for entry in stanza.findall("{urn:xmpp:sid:0}stanza-id")
            ):
                return None
        # A sender-generated groupchat id is not in the MUC reply namespace;
        # never register it as though a room service had assigned it.
        origins = stanza.findall("{urn:xmpp:sid:0}origin-id")
        origin_id = origins[0].get("id", "") if len(origins) == 1 else None
        if origins and (
            len(origins) != 1
            or not origin_id
            or not origin_id.strip()
            or len(origin_id.encode("utf-8")) > 1024
        ):
            return None
        ref_id = room_id if kind == "groupchat" else (origin_id or native_id)
        scope = json.dumps(
            [
                self.config.adapter_id,
                conversation,
                conversation if room_id else sender_scope,
                ref_id or native_id,
            ],
            ensure_ascii=False,
        )
        event_id = (
            "xmpp:" + hashlib.sha256(scope.encode()).hexdigest()
            if ref_id or native_id
            else "xmpp:" + uuid.uuid4().hex
        )
        relations: tuple[EventRelation, ...] = ()
        replies = stanza.findall("{urn:xmpp:reply:0}reply")
        reply_id = replies[0].get("id") if len(replies) == 1 else None
        if (
            reply_id is not None
            and reply_id.strip()
            and len(reply_id.encode("utf-8")) <= 1024
            and (kind != "groupchat" or conversation in trusted_rooms)
        ):
            if text is None:
                # Out-of-band file events carry no body, so the reply binding
                # stands without a quote-fallback range to strip.
                quoted = None
            else:
                text, quoted = reply_fallback(stanza, body, text)
                if not text.strip():
                    return None
            relations = (
                EventRelation(
                    relation_type="reply",
                    target_event_id=None,
                    target_native_ref=NativeRef(
                        self.config.adapter_id, conversation, reply_id
                    ),
                    key=None,
                    fallback_text=quoted,
                ),
            )
        relay_context = extract_context(stanza)
        # XEP-0421 occupant-id: the only stable sender anchor in anonymous
        # MUCs. Ambiguous or malformed elements are omitted, never guessed.
        occupant_id = None
        occupant_ids = stanza.findall("{urn:xmpp:occupant-id:0}occupant-id")
        if kind == "groupchat" and len(occupant_ids) == 1:
            value = occupant_ids[0].get("id", "")
            if (
                value.strip()
                and plain_text(value)
                and len(value.encode("utf-8")) <= 1024
            ):
                occupant_id = value
        if oob_url is not None:
            assert candidate is not None
            declared = AttachmentDescriptor(
                kind=candidate.kind,
                filename=candidate.filename,
                mime_type=candidate.mime_type,
            ).to_declared_payload()
            payload: dict[str, object] = {"attachment": declared}
            if candidate.filename is not None:
                payload["body"] = candidate.filename
            return CanonicalEvent(
                event_id=event_id,
                event_kind="message.file",
                schema_version=1,
                timestamp=timestamp,
                source_adapter=self.config.adapter_id,
                source_transport_id=sender,
                source_channel_id=conversation,
                parent_event_id=None,
                lineage=(),
                relations=relations,
                payload=payload,
                source_native_ref=(
                    NativeRef(self.config.adapter_id, conversation, ref_id)
                    if ref_id
                    else None
                ),
                metadata=EventMetadata(
                    transport=TransportMetadata(
                        protocol="xmpp",
                        substrate="ip",
                        transport_encrypted=transport_encrypted,
                    ),
                    native=NativeMetadata(
                        data={
                            "xmpp": {
                                "schema_version": 1,
                                "sender_jid": sender,
                                "nickname": nickname or None,
                                "message_type": kind,
                                "stanza_id": native_id,
                                "origin_id": origin_id,
                                "room_stanza_id": room_id,
                                "occupant_id": occupant_id,
                                "attachment_url": oob_url,
                                "public_facts": {
                                    "message_type": kind,
                                    "stanza_id_trusted": room_id is not None,
                                },
                            }
                        }
                    ),
                ),
            )
        return CanonicalEvent(
            event_id=event_id,
            event_kind="message.created",
            schema_version=1,
            timestamp=timestamp,
            source_adapter=self.config.adapter_id,
            source_transport_id=sender,
            source_channel_id=conversation,
            parent_event_id=None,
            lineage=(),
            relations=relations,
            payload=from_text(
                text, unstyled=stanza.find(f"{{{NAMESPACE}}}unstyled") is not None
            ).to_payload(),
            source_native_ref=(
                NativeRef(self.config.adapter_id, conversation, ref_id)
                if ref_id
                else None
            ),
            metadata=EventMetadata(
                transport=TransportMetadata(
                    protocol="xmpp",
                    substrate="ip",
                    transport_encrypted=transport_encrypted,
                ),
                native=NativeMetadata(
                    data={
                        "xmpp": {
                            "schema_version": 1,
                            "sender_jid": sender,
                            "nickname": nickname or None,
                            "message_type": kind,
                            "stanza_id": native_id,
                            "origin_id": origin_id,
                            "room_stanza_id": room_id,
                            "occupant_id": occupant_id,
                            # Explicitly opted-in projection of bounded source
                            # facts for core's transport-neutral bridge
                            # context; arbitrary native data never crosses it.
                            "public_facts": {
                                "message_type": kind,
                                "stanza_id_trusted": room_id is not None,
                            },
                            **(
                                {"relay": {"bridge_context": relay_context}}
                                if relay_context is not None
                                else {}
                            ),
                        }
                    }
                ),
            ),
        )
