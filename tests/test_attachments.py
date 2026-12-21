"""Attachment decode and seam-bounded inbound admission contracts."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import Any
from xml.etree.ElementTree import Element, SubElement

import pytest
from conftest import NOW
from medre.core.contracts.adapter import AdapterContext
from medre.core.events.attachments import (
    ATTACHMENT_PAYLOAD_KEY,
    attachment_descriptor_from_event_payload,
    declared_descriptor_from_event_payload,
)
from medre.core.ingress import (
    AttachmentLimits,
    AttachmentPolicyState,
    AttachmentRuntimeSeam,
    AttachmentTransferPermits,
    InboundAttachmentContent,
    StoredAttachmentContent,
)
from medre.core.storage.sqlite.storage import SQLiteStorage

from medre.adapters.xmpp.adapter import CAPABILITIES, XMPPAdapter
from medre.adapters.xmpp.codec import CLIENT, InboundStanza, XMPPCodec
from medre.adapters.xmpp.transfer import (
    AttachmentTransferError,
    parse_attachment_url,
)

FILE_URL = "https://upload.example.org:8443/some/Path%20report.png?sig=abc"
FILE_SHA = "sha256:" + hashlib.sha256(b"png-bytes").hexdigest()


def oob_stanza(
    *,
    url: str = FILE_URL,
    body: str | None = None,
    kind: str = "chat",
    sender: str = "alice@example.org/laptop",
    id: str = "native-1",
):
    root = Element(
        f"{{{CLIENT}}}message",
        {"from": sender, "type": kind, "id": id},
    )
    if body is not None:
        SubElement(root, f"{{{CLIENT}}}body").text = body
    if url is not None:
        x = SubElement(root, "{jabber:x:oob}x")
        SubElement(x, "{jabber:x:oob}url").text = url
    return root


def file_event(stanza_element, codec_config):
    event = XMPPCodec(codec_config).decode(stanza_element, timestamp=NOW)
    assert event is not None
    return event


def attachment_context(config, *, seam_enabled=True, fetch=None):
    """Build an AdapterContext with a real storage-backed seam."""
    state: dict[str, Any] = {
        "published": [],
        "admitted": [],
        "fetches": [],
        "loads": [],
    }

    async def build():
        storage = SQLiteStorage(":memory:")
        await storage.initialize()
        policy = AttachmentPolicyState(
            enabled=seam_enabled,
            max_attachment_bytes=4096,
            transfer_timeout_seconds=1.0,
        )
        permits = AttachmentTransferPermits(
            max_concurrent=2, acquire_timeout_seconds=0.5
        )
        from medre.core.storage.sqlite._attachments import StorageAttachmentAccess

        seam = (
            AttachmentRuntimeSeam(
                policy=policy,
                permits=permits,
                content=StorageAttachmentAccess(storage, policy),
            )
            if seam_enabled
            else None
        )

        async def publish(event):
            state["published"].append(event)

        async def admit(event, provenance, attachment=None):
            from medre.core.events.canonical import NativeMessageRef

            ref = event.source_native_ref
            native_ref = NativeMessageRef(
                id=f"nmr-{event.event_id}",
                event_id=event.event_id,
                adapter=event.source_adapter,
                native_channel_id=event.source_channel_id,
                native_message_id=ref.native_message_id if ref else None,
                native_thread_id=None,
                native_relation_id=None,
                direction="inbound",
                created_at=event.timestamp,
            )
            result = await storage.admit_ingress(
                event,
                native_ref,
                provenance,
                attachment=attachment,
                attachment_limits=AttachmentLimits(
                    max_attachment_bytes=4096,
                    max_retained_bytes=1_000_000,
                ),
            )
            state["admitted"].append((event, provenance, attachment, result))
            return result

        ctx = AdapterContext(
            "xmpp-test",
            publish_inbound=publish,
            logger=logging.getLogger("xmpp-test"),
            clock=lambda: NOW,
            shutdown_event=asyncio.Event(),
            admit_inbound=admit,
            attachments=seam,
        )
        state["storage"] = storage
        state["policy"] = policy
        state["permits"] = permits
        return ctx

    return state, build


async def receive_file(adapter, stanza_element=None):
    await adapter._receive(InboundStanza(stanza_element or oob_stanza()))


# ---------------------------------------------------------------------------
# URL parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url,kind",
    [
        ("https://files.example.org/a/b/report.png", "image"),
        ("https://files.example.org/a/b/voice.ogg", "audio"),
        ("https://files.example.org/a/b/clip.mp4", "video"),
        ("https://files.example.org/a/b/archive.tar.gz", "file"),
        ("http://files.example.org/plain", "file"),
    ],
)
def test_parse_attachment_url_classifies_media_kinds(url, kind):
    parsed = parse_attachment_url(url)
    assert parsed is not None
    assert parsed.kind == kind
    assert parsed.url == url


def test_parse_attachment_url_derives_name_and_mime():
    parsed = parse_attachment_url(FILE_URL)
    assert parsed is not None
    assert parsed.filename == "Path report.png"
    assert parsed.mime_type == "image/png"


def test_parse_attachment_url_rejects_non_http_schemes():
    assert parse_attachment_url("ftp://files.example.org/x.png") is None
    assert parse_attachment_url("file:///etc/passwd") is None
    assert parse_attachment_url("mailto:alice@example.org") is None


def test_parse_attachment_url_rejects_unbounded_or_unwritable_urls():
    assert parse_attachment_url("https://files.example.org/x y.png") is None
    assert parse_attachment_url("https://files.example.org/x\ty.png") is None
    assert parse_attachment_url("https://files.example.org/" + "a" * 4096) is None
    assert parse_attachment_url("https:///no-host.png") is None


def test_parse_attachment_url_without_a_usable_name_has_none():
    parsed = parse_attachment_url("https://files.example.org/")
    assert parsed is not None
    assert parsed.filename is None
    overlong = parse_attachment_url("https://files.example.org/" + "a" * 300)
    assert overlong is not None
    assert overlong.filename is None


# ---------------------------------------------------------------------------
# Inbound decode
# ---------------------------------------------------------------------------


async def test_oob_reference_decodes_to_file_event(config):
    event = file_event(oob_stanza(body=FILE_URL), config)
    assert event.event_kind == "message.file"
    descriptor = declared_descriptor_from_event_payload(event.payload)
    assert descriptor is not None
    assert descriptor.kind == "image"
    assert descriptor.filename == "Path report.png"
    assert descriptor.mime_type == "image/png"
    declared = event.payload[ATTACHMENT_PAYLOAD_KEY]
    assert "content_ref" not in declared
    assert "unavailable_reason" not in declared
    assert event.payload["body"] == "Path report.png"
    assert event.metadata.native.data["xmpp"]["attachment_url"] == FILE_URL
    assert event.source_native_ref is not None
    assert event.source_native_ref.native_message_id == "native-1"


async def test_oob_reference_without_body_still_decodes(config):
    event = file_event(oob_stanza(body=None), config)
    assert event is not None and event.event_kind == "message.file"


async def test_oob_caption_body_is_never_relayed_as_text(config):
    event = file_event(oob_stanza(body="check this out"), config)
    assert event.event_kind == "message.file"
    assert event.payload["body"] == "Path report.png"


async def test_oob_in_a_trusted_room_keeps_room_scoping(config):
    sender = f"{config.rooms[0]}/bob"
    element = oob_stanza(
        url="https://files.example.org/a.png",
        sender=sender,
        kind="groupchat",
        id="room-1",
    )
    SubElement(
        element, "{urn:xmpp:sid:0}stanza-id", {"by": config.rooms[0], "id": "sid-1"}
    )
    trusted = frozenset({config.rooms[0]})
    event = XMPPCodec(config).decode(element, timestamp=NOW, trusted_rooms=trusted)
    assert event is not None and event.event_kind == "message.file"
    assert event.source_channel_id == config.rooms[0]
    assert event.source_native_ref is not None
    assert event.source_native_ref.native_message_id == "sid-1"


@pytest.mark.parametrize(
    "url,body",
    [
        ("ftp://files.example.org/x.png", "ftp://files.example.org/x.png"),
        ("https://files.example.org/x y.png", None),
    ],
)
async def test_unusable_references_fall_back_to_text_rules(config, url, body):
    element = oob_stanza(url=url, body=body)
    if body is None:
        element = oob_stanza(url=url, body="kept text")
    event = XMPPCodec(config).decode(element, timestamp=NOW)
    assert event is not None and event.event_kind == "message.created"


async def test_reference_without_a_usable_name_stays_a_file_event(config):
    event = file_event(oob_stanza(body=None, url="https://files.example.org/"), config)
    assert event.event_kind == "message.file"
    assert "body" not in event.payload
    declared = declared_descriptor_from_event_payload(event.payload)
    assert declared is not None
    assert declared.filename is None


async def test_unusable_reference_without_body_yields_no_event(config):
    assert (
        XMPPCodec(config).decode(oob_stanza(url="ftp://x/y", body=None), timestamp=NOW)
        is None
    )


async def test_ambiguous_oob_references_fall_back_to_text(config):
    element = oob_stanza(body="text first")
    extra = SubElement(element, "{jabber:x:oob}x")
    SubElement(extra, "{jabber:x:oob}url").text = "https://files.example.org/2.png"
    event = XMPPCodec(config).decode(element, timestamp=NOW)
    assert event is not None and event.event_kind == "message.created"


async def test_oob_inside_mutations_and_delays_yields_no_event(config):
    element = oob_stanza(body=FILE_URL)
    SubElement(element, "{urn:xmpp:message-retract:0}retract", {"id": "native-1"})
    assert XMPPCodec(config).decode(element, timestamp=NOW) is None
    delayed = oob_stanza(body=FILE_URL)
    SubElement(delayed, "{urn:xmpp:delay}delay", {"stamp": "2026-01-01T00:00:00Z"})
    assert XMPPCodec(config).decode(delayed, timestamp=NOW) is None


async def test_own_account_oob_echo_is_never_admitted(config):
    element = oob_stanza(sender=f"{config.jid.split('/')[0]}/res")
    assert XMPPCodec(config).decode(element, timestamp=NOW) is None


# ---------------------------------------------------------------------------
# Inbound admission through the seam
# ---------------------------------------------------------------------------


async def test_live_reference_downloads_bounded_and_admits_bytes(config):
    state, build = attachment_context(config)
    ctx = await build()
    fetches: list[tuple[str, int]] = []

    async def fetch(url, *, max_bytes):
        fetches.append((url, max_bytes))
        return b"png-bytes"

    adapter = XMPPAdapter(config, fetcher=fetch)
    adapter.ctx = ctx
    adapter._mark_started(ctx)
    await receive_file(adapter)
    assert fetches == [(FILE_URL, 4096)]
    assert len(state["admitted"]) == 1
    event, provenance, attachment, result = state["admitted"][0]
    assert provenance == "live"
    assert isinstance(attachment, InboundAttachmentContent)
    assert attachment.data == b"png-bytes"
    assert result.attachment is not None and result.attachment.retained
    assert result.attachment.content_ref == FILE_SHA
    loaded = await ctx.attachments.content.load_for_event(event.event_id, FILE_SHA)
    assert isinstance(loaded, StoredAttachmentContent)
    assert loaded.data == b"png-bytes"
    assert loaded.size_bytes == 9
    await state["storage"].close()


async def test_reference_without_policy_admits_descriptor_only(config):
    state, build = attachment_context(config, seam_enabled=False)
    ctx = await build()
    fetches: list[tuple[str, int]] = []

    async def fetch(url, *, max_bytes):
        fetches.append((url, max_bytes))
        return b"png-bytes"

    adapter = XMPPAdapter(config, fetcher=fetch)
    adapter.ctx = ctx
    adapter._mark_started(ctx)
    await receive_file(adapter)
    assert fetches == []
    assert state["admitted"] == []
    assert len(state["published"]) == 1
    event = state["published"][0]
    descriptor = attachment_descriptor_from_event_payload(event.payload)
    assert descriptor is not None
    assert descriptor.unavailable_reason == "policy_disabled"
    await state["storage"].close()


@pytest.mark.parametrize("reason", ["oversized", "fetch_exhausted"])
async def test_failed_reference_transfer_admits_honest_descriptor(config, reason):
    state, build = attachment_context(config)
    ctx = await build()

    async def fetch(url, *, max_bytes):
        raise AttachmentTransferError("refused", reason=reason)

    adapter = XMPPAdapter(config, fetcher=fetch)
    adapter.ctx = ctx
    adapter._mark_started(ctx)
    await receive_file(adapter)
    assert state["published"] == []
    assert len(state["admitted"]) == 1
    event, provenance, attachment, _result = state["admitted"][0]
    assert attachment is None
    descriptor = attachment_descriptor_from_event_payload(event.payload)
    assert descriptor is not None
    assert descriptor.unavailable_reason == reason
    await state["storage"].close()


async def test_closed_transfer_gate_degrades_to_fetch_exhausted(config):
    state, build = attachment_context(config)
    ctx = await build()
    ctx.attachments.permits.close()

    async def fetch(url, *, max_bytes):
        raise AssertionError("fetch must not run without a permit")

    adapter = XMPPAdapter(config, fetcher=fetch)
    adapter.ctx = ctx
    adapter._mark_started(ctx)
    await receive_file(adapter)
    event, _provenance, attachment, _result = state["admitted"][0]
    descriptor = attachment_descriptor_from_event_payload(event.payload)
    assert descriptor is not None
    assert descriptor.unavailable_reason == "fetch_exhausted"
    await state["storage"].close()


async def test_slow_reference_transfer_times_out_to_fetch_exhausted(config):
    state, build = attachment_context(config)
    ctx = await build()

    async def fetch(url, *, max_bytes):
        await asyncio.sleep(2)
        return b"late"

    adapter = XMPPAdapter(config, fetcher=fetch)
    adapter.ctx = ctx
    adapter._mark_started(ctx)
    await receive_file(adapter)
    event, _provenance, attachment, _result = state["admitted"][0]
    descriptor = attachment_descriptor_from_event_payload(event.payload)
    assert descriptor is not None
    assert descriptor.unavailable_reason == "fetch_exhausted"
    await state["storage"].close()


async def test_oversized_downloaded_bytes_resolve_at_admission(config):
    state, build = attachment_context(config)
    ctx = await build()

    async def fetch(url, *, max_bytes):
        return b"x" * 5000

    adapter = XMPPAdapter(config, fetcher=fetch)
    adapter.ctx = ctx
    adapter._mark_started(ctx)
    await receive_file(adapter)
    event, _provenance, attachment, result = state["admitted"][0]
    assert attachment is not None
    assert result.attachment is not None
    assert not result.attachment.retained
    assert result.attachment.reason == "oversized"
    await state["storage"].close()


# ---------------------------------------------------------------------------
# Capability declaration
# ---------------------------------------------------------------------------


async def test_declared_capability_carries_attachments(config):
    assert CAPABILITIES.attachments is True
