"""Attachment decode, seam-bounded transfer and referenced delivery contracts."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import threading
import time
from dataclasses import replace
from typing import Any
from xml.etree.ElementTree import Element, SubElement

import pytest
from conftest import NOW
from medre.core.contracts.adapter import (
    AdapterContext,
    AdapterPermanentError,
    AdapterSendError,
)
from medre.core.events.attachments import (
    ATTACHMENT_PAYLOAD_KEY,
    attachment_descriptor_from_event_payload,
    declared_descriptor_from_event_payload,
)
from medre.core.ingress import (
    AttachmentContentUnavailableError,
    AttachmentLimits,
    AttachmentPolicyState,
    AttachmentRuntimeSeam,
    AttachmentTransferPermits,
    AttachmentTransferPermitTimeoutError,
    InboundAttachmentContent,
    StoredAttachmentContent,
)
from medre.core.rendering.renderer import RenderingContext, RenderingResult
from medre.core.storage.sqlite.storage import SQLiteStorage

from medre.adapters.xmpp.adapter import XMPPAdapter, validate_payload
from medre.adapters.xmpp.bridge_context import decode_context
from medre.adapters.xmpp.codec import CLIENT, InboundStanza, XMPPCodec
from medre.adapters.xmpp.fake import FakeXMPPAdapter
from medre.adapters.xmpp.renderer import XMPPRenderer
from medre.adapters.xmpp.transfer import (
    AttachmentTransferError,
    fetch_attachment_bytes,
    parse_attachment_url,
)

pytestmark = pytest.mark.usefixtures("config")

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


def retained_event(event, content_ref: str, size: int):
    import msgspec

    descriptor = declared_descriptor_from_event_payload(event.payload)
    assert descriptor is not None
    payload = dict(event.payload)
    payload[ATTACHMENT_PAYLOAD_KEY] = descriptor.with_retained_content(
        content_ref, size
    ).to_payload()
    return msgspec.structs.replace(event, payload=payload)


def render_context(**updates):
    return replace(
        RenderingContext("direct", "xmpp-test", "room@conference.example.org", "xmpp"),
        **updates,
    )


def attachment_context(config, *, seam_enabled=True, fetch=None, content=None):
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
                content=content or StorageAttachmentAccess(storage, policy),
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


def test_xml_safe_rejects_surrogates_and_noncharacters():
    from medre.adapters.xmpp.transfer import _xml_safe

    assert _xml_safe("a\ud800.png") is False
    assert _xml_safe("a\udfff.png") is False
    assert _xml_safe("a\ufffe.png") is False
    assert _xml_safe("a\uffff.png") is False
    assert _xml_safe("a\ufffd.png") is True


def test_unencodable_filename_characters_fall_back_to_no_name():
    parsed = parse_attachment_url("https://files.example.org/a%EF%BF%BE.png")
    assert parsed is not None
    assert parsed.filename is None


def test_parse_attachment_url_survives_malformed_url_syntax():
    assert parse_attachment_url("http://[") is None


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8080/report.png",
        "http://[::1]/report.png",
        "http://169.254.169.254/latest/meta-data.png",
        "http://10.1.2.3/report.png",
        "http://192.168.1.10/report.png",
        "http://100.64.1.1/report.png",
    ],
)
def test_parse_attachment_url_rejects_private_or_link_local_hosts(url):
    assert parse_attachment_url(url) is None


def test_attachment_allowlist_permits_exact_literal_hosts():
    parsed = parse_attachment_url(
        "http://127.0.0.1:8080/report.png",
        allowed_hosts=frozenset({"127.0.0.1"}),
    )
    assert parsed is not None
    assert (
        parse_attachment_url(
            "http://[::1]/report.png", allowed_hosts=frozenset({"127.0.0.1"})
        )
        is None
    )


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


@pytest.mark.parametrize("body", [None, "check this out"])
async def test_oob_reply_markup_keeps_the_reply_relation(config, body):
    """XEP-0201 reply markup binds file events even without a text body."""
    message = oob_stanza(body=body)
    SubElement(message, "{urn:xmpp:reply:0}reply", {"id": "parent-msg"})
    event = file_event(message, config)
    assert event.event_kind == "message.file"
    assert len(event.relations) == 1
    relation = event.relations[0]
    assert relation.relation_type == "reply"
    assert relation.target_event_id is None
    assert relation.target_native_ref.native_message_id == "parent-msg"
    assert relation.fallback_text is None


async def test_untrusted_room_file_reply_keeps_no_relation(config):
    message = oob_stanza(body=None, kind="groupchat", sender=f"{config.rooms[0]}/bob")
    SubElement(message, "{urn:xmpp:reply:0}reply", {"id": "room-msg"})
    event = file_event(message, config)
    assert event.event_kind == "message.file"
    assert not event.relations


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


async def test_private_reference_falls_back_to_text_rules(config):
    element = oob_stanza(
        url="http://169.254.169.254/latest/meta-data", body="kept text"
    )
    event = XMPPCodec(config).decode(element, timestamp=NOW)
    assert event is not None and event.event_kind == "message.created"
    assert event.payload["body"] == "kept text"


async def test_allowlisted_reference_still_decodes_to_a_file_event(config):
    allowlisted = replace(config, allowed_attachment_hosts=("127.0.0.1",))
    element = oob_stanza(url="http://127.0.0.1:8080/report.png", body=None)
    event = XMPPCodec(allowlisted).decode(element, timestamp=NOW)
    assert event is not None and event.event_kind == "message.file"


async def test_malformed_reference_syntax_falls_back_to_text_rules(config):
    element = oob_stanza(url="https://[broken/file.png", body="kept text")
    event = XMPPCodec(config).decode(element, timestamp=NOW)
    assert event is not None and event.event_kind == "message.created"
    assert event.payload["body"] == "kept text"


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


@pytest.mark.xmpp_sdk
async def test_fetch_refuses_hosts_resolving_into_forbidden_ranges(monkeypatch):
    import socket

    loop = asyncio.get_running_loop()

    async def private_resolution(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.1.2.3", port or 0))]

    monkeypatch.setattr(loop, "getaddrinfo", private_resolution)
    with pytest.raises(AttachmentTransferError, match="forbidden network") as raised:
        await fetch_attachment_bytes(
            "http://files.internal.example.org/report.png", max_bytes=1024
        )
    assert raised.value.reason == "fetch_exhausted"


@pytest.mark.xmpp_sdk
async def test_private_resolution_admits_an_unavailable_descriptor(config, monkeypatch):
    import socket

    state, build = attachment_context(config)
    ctx = await build()
    loop = asyncio.get_running_loop()

    async def private_resolution(host, port, *args, **kwargs):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.0.20", port or 0))
        ]

    monkeypatch.setattr(loop, "getaddrinfo", private_resolution)
    adapter = XMPPAdapter(config)
    adapter.ctx = ctx
    adapter._mark_started(ctx)
    await receive_file(adapter)
    event, _provenance, attachment, _result = state["admitted"][0]
    assert attachment is None
    descriptor = attachment_descriptor_from_event_payload(event.payload)
    assert descriptor is not None
    assert descriptor.unavailable_reason == "fetch_exhausted"
    await state["storage"].close()


@pytest.mark.xmpp_sdk
async def test_redirect_off_the_admissible_hosts_is_refused(monkeypatch):
    import socket

    from aiohttp import web

    requests_seen: list[str] = []

    async def redirect(request):
        requests_seen.append(request.path_qs)
        raise web.HTTPFound(
            str(request.url.with_host("127.0.0.1").with_path("/private/report.png"))
        )

    app = web.Application()
    app.router.add_get("/file", redirect)
    runner = web.AppRunner(app)
    loop = asyncio.get_running_loop()

    async def loopback_resolution(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port or 0))]

    monkeypatch.setattr(loop, "getaddrinfo", loopback_resolution)
    try:
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        with pytest.raises(AttachmentTransferError, match="admissible hosts") as raised:
            await fetch_attachment_bytes(
                f"http://files.example.org:{port}/file",
                max_bytes=1024,
                allowed_hosts=frozenset({"files.example.org"}),
            )
        assert raised.value.reason == "fetch_exhausted"
        assert requests_seen == ["/file"]
    finally:
        await runner.cleanup()


@pytest.mark.xmpp_sdk
async def test_redirect_hop_budget_is_bounded(monkeypatch):
    import socket

    from aiohttp import web

    requests_seen: list[str] = []

    async def redirect(request):
        requests_seen.append(request.path_qs)
        raise web.HTTPFound(str(request.url.with_path("/file")))

    app = web.Application()
    app.router.add_get("/file", redirect)
    runner = web.AppRunner(app)
    loop = asyncio.get_running_loop()

    async def loopback_resolution(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port or 0))]

    monkeypatch.setattr(loop, "getaddrinfo", loopback_resolution)
    try:
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        with pytest.raises(AttachmentTransferError, match="hop budget") as raised:
            await fetch_attachment_bytes(
                f"http://files.example.org:{port}/file",
                max_bytes=1024,
                allowed_hosts=frozenset({"files.example.org"}),
            )
        assert raised.value.reason == "fetch_exhausted"
        assert len(requests_seen) == 11
    finally:
        await runner.cleanup()


async def test_attachment_allowlist_reaches_the_fetcher(config):
    state, build = attachment_context(config)
    ctx = await build()
    seen: list[frozenset[str]] = []

    async def fetch(url, *, max_bytes, allowed_hosts=frozenset()):
        seen.append(allowed_hosts)
        return b"png-bytes"

    allowlisted = replace(
        config, allowed_attachment_hosts=("files.example.org", "127.0.0.1")
    )
    adapter = XMPPAdapter(allowlisted, fetcher=fetch)
    adapter.ctx = ctx
    adapter._mark_started(ctx)
    await receive_file(adapter)
    assert seen == [frozenset({"files.example.org", "127.0.0.1"})]
    await state["storage"].close()


async def test_live_reference_downloads_bounded_and_admits_bytes(config):
    state, build = attachment_context(config)
    ctx = await build()
    fetches: list[tuple[str, int]] = []

    async def fetch(url, *, max_bytes, allowed_hosts=frozenset()):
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

    async def fetch(url, *, max_bytes, allowed_hosts=frozenset()):
        fetches.append((url, max_bytes))
        return b"png-bytes"

    adapter = XMPPAdapter(config, fetcher=fetch)
    adapter.ctx = ctx
    adapter._mark_started(ctx)
    await receive_file(adapter)
    assert fetches == []
    assert state["published"] == []
    assert len(state["admitted"]) == 1
    event, provenance, attachment, result = state["admitted"][0]
    assert provenance == "live"
    assert attachment is None
    descriptor = attachment_descriptor_from_event_payload(event.payload)
    assert descriptor is not None
    assert descriptor.unavailable_reason == "policy_disabled"
    await state["storage"].close()


@pytest.mark.parametrize("reason", ["oversized", "fetch_exhausted"])
async def test_failed_reference_transfer_admits_honest_descriptor(config, reason):
    state, build = attachment_context(config)
    ctx = await build()

    async def fetch(url, *, max_bytes, allowed_hosts=frozenset()):
        raise AttachmentTransferError("refused", reason=reason)

    adapter = XMPPAdapter(config, fetcher=fetch)
    adapter.ctx = ctx
    adapter._mark_started(ctx)
    await receive_file(adapter)
    assert state["published"] == []
    assert len(state["admitted"]) == 1
    event, provenance, attachment, result = state["admitted"][0]
    assert attachment is None
    descriptor = attachment_descriptor_from_event_payload(event.payload)
    assert descriptor is not None
    assert descriptor.unavailable_reason == reason
    await state["storage"].close()


async def test_closed_transfer_gate_degrades_to_fetch_exhausted(config):
    state, build = attachment_context(config)
    ctx = await build()
    ctx.attachments.permits.close()

    async def fetch(url, *, max_bytes, allowed_hosts=frozenset()):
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

    async def fetch(url, *, max_bytes, allowed_hosts=frozenset()):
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

    async def fetch(url, *, max_bytes, allowed_hosts=frozenset()):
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
# Outbound rendering
# ---------------------------------------------------------------------------


async def rendered_file_context(config):
    """Render one retained file event and return its embedded context text."""
    event = file_event(oob_stanza(body=FILE_URL), config)
    retained = retained_event(event, FILE_SHA, 9)
    renderer = XMPPRenderer({config.adapter_id: config})
    result = await renderer.render(retained, render_context())
    return result.payload["bridge_context"]


async def test_retained_file_event_renders_referenced_payload(config):
    event = file_event(oob_stanza(body=FILE_URL), config)
    retained = retained_event(event, FILE_SHA, 9)
    renderer = XMPPRenderer({config.adapter_id: config})
    assert renderer.can_render(retained, render_context())
    result = await renderer.render(retained, render_context())
    context = decode_context(result.payload.pop("bridge_context"))
    assert context is not None
    assert context["source"]["adapter"] == event.source_adapter
    assert result.payload == {
        "to": config.rooms[0],
        "type": "groupchat",
        "attachment": {
            "content_ref": FILE_SHA,
            "filename": "Path report.png",
            "mime_type": "image/png",
        },
    }


async def test_file_rendering_omits_context_when_embedding_disabled(config):
    private = replace(config, metadata_embedding=False)
    event = file_event(oob_stanza(body=FILE_URL), config)
    retained = retained_event(event, FILE_SHA, 9)
    renderer = XMPPRenderer({private.adapter_id: private})
    result = await renderer.render(retained, render_context())
    assert "bridge_context" not in result.payload


async def test_unavailable_file_event_is_not_renderable(config):
    import msgspec

    event = file_event(oob_stanza(body=FILE_URL), config)
    payload = dict(event.payload)
    payload[ATTACHMENT_PAYLOAD_KEY] = (
        declared_descriptor_from_event_payload(event.payload)
        .with_unavailable("policy_disabled")
        .to_payload()
    )
    unavailable = msgspec.structs.replace(event, payload=payload)
    renderer = XMPPRenderer({config.adapter_id: config})
    assert not renderer.can_render(unavailable, render_context())
    assert not renderer.can_render(
        unavailable, render_context(delivery_strategy="fallback_text")
    )
    assert not renderer.can_render(
        unavailable, render_context(delivery_strategy="skip")
    )


async def test_text_rendering_unchanged_for_file_capability(config):
    from conftest import stanza as text_stanza

    event = XMPPCodec(config).decode(text_stanza(), timestamp=NOW)
    renderer = XMPPRenderer({config.adapter_id: config})
    result = await renderer.render(event, render_context())
    assert "attachment" not in result.payload


# ---------------------------------------------------------------------------
# Payload validation and delivery
# ---------------------------------------------------------------------------


def attachment_payload(config, **overrides):
    payload = {
        "to": config.rooms[0],
        "type": "groupchat",
        "attachment": {
            "content_ref": FILE_SHA,
            "filename": "Path report.png",
            "mime_type": "image/png",
        },
    }
    payload.update(overrides)
    return payload


def attachment_rendering(config, payload):
    return RenderingResult("event-1", "xmpp-test", config.rooms[0], payload, {})


def test_attachment_payload_validation_accepts_the_rendered_form(config):
    validated = validate_payload(
        attachment_rendering(config, attachment_payload(config)), config
    )
    assert validated["attachment"]["content_ref"] == FILE_SHA


@pytest.mark.parametrize(
    "overrides",
    [
        {"body": "caption"},
        {"unstyled": "true"},
        {"reply_id": "native-1"},
        {"bridge_context": "{}"},
    ],
)
def test_attachment_payload_rejects_text_only_fields(config, overrides):
    with pytest.raises(AdapterPermanentError):
        validate_payload(
            attachment_rendering(config, attachment_payload(config, **overrides)),
            config,
        )


async def test_attachment_payload_admits_decodable_bridge_context(config):
    context = await rendered_file_context(config)
    payload = attachment_payload(config, bridge_context=context)
    validated = validate_payload(attachment_rendering(config, payload), config)
    assert validated["bridge_context"] == context


def test_attachment_payload_rejects_forged_or_malformed_references(config):
    with pytest.raises(AdapterPermanentError):
        validate_payload(
            attachment_rendering(
                config,
                attachment_payload(
                    config, attachment={"content_ref": "https://evil.example.org"}
                ),
            ),
            config,
        )
    with pytest.raises(AdapterPermanentError):
        validate_payload(
            attachment_rendering(
                config,
                attachment_payload(
                    config,
                    attachment={"content_ref": FILE_SHA, "filename": "x" * 400},
                ),
            ),
            config,
        )


async def test_attachment_payload_rejects_undecodable_bridge_context(config):
    payload = attachment_payload(config, bridge_context="not-json")
    with pytest.raises(AdapterPermanentError):
        validate_payload(attachment_rendering(config, payload), config)


class StubContent:
    def __init__(self, result: Any) -> None:
        self.result = result
        self.calls: list[tuple[str, str]] = []

    async def load_for_event(self, event_id, content_ref):
        self.calls.append((event_id, content_ref))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class StalledContent:
    """Retained content whose load blocks in a worker past any deadline."""

    def __init__(self, inner, started, release):
        self.inner = inner
        self.started = started
        self.release = release

    async def load_for_event(self, event_id, content_ref):
        await asyncio.to_thread(self._stall)
        return await self.inner.load_for_event(event_id, content_ref)

    def _stall(self):
        self.started.set()
        self.release.wait(5.0)


def single_permit_seam(ctx, content, timeout):
    """Rebuild the seam with one transfer permit and the given deadline."""
    return replace(
        ctx.attachments,
        policy=replace(ctx.attachments.policy, transfer_timeout_seconds=timeout),
        permits=AttachmentTransferPermits(
            max_concurrent=1, acquire_timeout_seconds=0.25
        ),
        content=content,
    )


class StubSession:
    def __init__(self) -> None:
        self.state = "healthy"
        self.uploads: list[dict[str, Any]] = []
        self.files: list[tuple[str, str, str]] = []
        self.sent_contexts: list[object] = []

    async def start(self) -> None: ...

    async def stop(self, timeout: float = 5.0) -> None: ...

    async def send(self, payload) -> str | None:
        raise AssertionError("attachment delivery must not use the text path")

    async def send_typing(self, update) -> None: ...

    async def upload_file(self, data, *, filename=None, mime_type=None) -> str:
        self.uploads.append(
            {"data": data, "filename": filename, "mime_type": mime_type}
        )
        return "https://upload.example.org/get/report.png"

    async def send_file(self, to, message_type, url, bridge_context=None) -> str | None:
        self.files.append((to, message_type, url))
        self.sent_contexts.append(bridge_context)
        return "wire-file-id"


async def deliver_attachment(
    config,
    *,
    seam_enabled=True,
    content_result=None,
    session=None,
    payload_overrides=None,
):
    state, build = attachment_context(
        config,
        seam_enabled=seam_enabled,
        content=StubContent(content_result) if content_result is not None else None,
    )
    ctx = await build()
    session = session or StubSession()
    adapter = XMPPAdapter(config, session_factory=lambda *_: session)
    adapter.ctx = ctx
    adapter.session = session
    adapter._mark_started(ctx)
    event = file_event(oob_stanza(body=FILE_URL), config)
    retained = retained_event(event, FILE_SHA, 9)
    payload = attachment_payload(config, **(payload_overrides or {}))
    result = RenderingResult(
        retained.event_id, "xmpp-test", config.rooms[0], payload, {}
    )
    try:
        handoff = await adapter.deliver(result)
        return handoff, session, state
    finally:
        await state["storage"].close()


async def test_delivery_loads_retained_bytes_and_uploads_once(config):
    handoff, session, state = await deliver_attachment(
        config,
        content_result=StoredAttachmentContent(FILE_SHA, 9, b"png-bytes"),
    )
    assert session.uploads == [
        {
            "data": b"png-bytes",
            "filename": "Path report.png",
            "mime_type": "image/png",
        }
    ]
    assert session.files == [
        (config.rooms[0], "groupchat", "https://upload.example.org/get/report.png")
    ]
    assert handoff.disposition == "transport_handoff"
    assert handoff.confirmation_level == "local_transport"
    assert handoff.native_message_id == "wire-file-id"


async def test_delivery_forwards_decodable_bridge_context(config):
    context = await rendered_file_context(config)
    handoff, session, _state = await deliver_attachment(
        config,
        content_result=StoredAttachmentContent(FILE_SHA, 9, b"png-bytes"),
        payload_overrides={"bridge_context": context},
    )
    assert session.sent_contexts == [context]


async def test_delivery_omits_context_when_not_rendered(config):
    handoff, session, _state = await deliver_attachment(
        config,
        content_result=StoredAttachmentContent(FILE_SHA, 9, b"png-bytes"),
    )
    assert session.sent_contexts == [None]


async def test_stop_during_a_blocked_upload_keeps_a_typed_error(config):
    """A session retired mid-delivery surfaces the captured transport's error."""
    state, build = attachment_context(
        config,
        content=StubContent(StoredAttachmentContent(FILE_SHA, 9, b"png-bytes")),
    )
    ctx = await build()
    session = StubSession()
    gate = asyncio.Event()
    started = asyncio.Event()

    async def blocked_upload(data, *, filename=None, mime_type=None):
        session.uploads.append(
            {"data": data, "filename": filename, "mime_type": mime_type}
        )
        started.set()
        await gate.wait()
        return "https://upload.example.org/get/report.png"

    async def refusing_send_file(to, message_type, url, bridge_context=None):
        raise AdapterSendError("XMPP session is not ready")

    session.upload_file = blocked_upload
    session.send_file = refusing_send_file
    adapter = XMPPAdapter(config, session_factory=lambda *_: session)
    adapter.ctx = ctx
    adapter.session = session
    adapter._mark_started(ctx)
    payload = attachment_payload(config)
    result = RenderingResult("event-1", "xmpp-test", config.rooms[0], payload, {})
    delivery = asyncio.ensure_future(adapter.deliver(result))
    try:
        await asyncio.wait_for(started.wait(), 1.0)
        await adapter.stop()
        gate.set()
        with pytest.raises(AdapterSendError):
            await delivery
    finally:
        await state["storage"].close()


async def test_load_deadline_keeps_the_permit_until_the_load_stops(config):
    """A stalled retained load past the deadline still counts against the cap."""
    started = threading.Event()
    release = threading.Event()
    content = StalledContent(
        StubContent(StoredAttachmentContent(FILE_SHA, 9, b"png-bytes")),
        started,
        release,
    )
    state, build = attachment_context(config, content=content)
    ctx = await build()
    ctx.attachments = single_permit_seam(ctx, content, 0.05)
    session = StubSession()
    adapter = XMPPAdapter(config, session_factory=lambda *_: session)
    adapter.ctx = ctx
    adapter.session = session
    adapter._mark_started(ctx)
    payload = attachment_payload(config)
    result = RenderingResult("event-1", "xmpp-test", config.rooms[0], payload, {})
    try:
        start = time.monotonic()
        with pytest.raises(AdapterSendError, match="timed out"):
            await adapter.deliver(result)
        assert time.monotonic() - start < 1.0
        assert await asyncio.to_thread(started.wait, 5.0)
        with pytest.raises(AttachmentTransferPermitTimeoutError):
            async with ctx.attachments.permits.acquire():
                pass
        release.set()
        deadline = time.monotonic() + 5.0
        while True:
            try:
                async with ctx.attachments.permits.acquire():
                    break
            except AttachmentTransferPermitTimeoutError:
                assert (
                    time.monotonic() < deadline
                ), "the reaper never released the transfer permit"
                await asyncio.sleep(0.05)
    finally:
        await state["storage"].close()


async def test_shutdown_cancellation_keeps_the_read_permit(config):
    """A cancelled delivery hands the permit to the reaper like a deadline."""
    started = threading.Event()
    release = threading.Event()
    content = StalledContent(
        StubContent(StoredAttachmentContent(FILE_SHA, 9, b"png-bytes")),
        started,
        release,
    )
    state, build = attachment_context(config, content=content)
    ctx = await build()
    ctx.attachments = single_permit_seam(ctx, content, 5.0)
    session = StubSession()
    adapter = XMPPAdapter(config, session_factory=lambda *_: session)
    adapter.ctx = ctx
    adapter.session = session
    adapter._mark_started(ctx)
    payload = attachment_payload(config)
    result = RenderingResult("event-1", "xmpp-test", config.rooms[0], payload, {})
    delivery = asyncio.ensure_future(adapter.deliver(result))
    try:
        assert await asyncio.to_thread(started.wait, 5.0)
        delivery.cancel()
        with pytest.raises(asyncio.CancelledError):
            await delivery
        with pytest.raises(AttachmentTransferPermitTimeoutError):
            async with ctx.attachments.permits.acquire():
                pass
        release.set()
        deadline = time.monotonic() + 5.0
        while True:
            try:
                async with ctx.attachments.permits.acquire():
                    break
            except AttachmentTransferPermitTimeoutError:
                assert time.monotonic() < deadline, "permit leaked after cancellation"
                await asyncio.sleep(0.05)
    finally:
        await state["storage"].close()


async def test_delivery_without_policy_is_permanent(config):
    with pytest.raises(AdapterPermanentError):
        await deliver_attachment(config, seam_enabled=False)


async def test_delivery_with_missing_content_is_permanent(config):
    with pytest.raises(AdapterPermanentError):
        await deliver_attachment(
            config,
            content_result=AttachmentContentUnavailableError(
                "gone", reason="content_missing"
            ),
        )
    with pytest.raises(AdapterPermanentError):
        await deliver_attachment(
            config,
            content_result=AttachmentContentUnavailableError(
                "gone", reason="policy_disabled"
            ),
        )


async def test_delivery_over_the_transfer_budget_is_permanent(config):
    with pytest.raises(AdapterPermanentError):
        await deliver_attachment(
            config,
            content_result=StoredAttachmentContent(FILE_SHA, 5000, b"x" * 5000),
        )


async def test_delivery_timeout_is_transient(config):
    """A closed transfer permit refuses delivery with the timeout contract."""
    state, build = attachment_context(config)
    ctx = await build()
    ctx.attachments.permits.close()
    session = StubSession()
    adapter = XMPPAdapter(config, session_factory=lambda *_: session)
    adapter.ctx = ctx
    adapter.session = session
    adapter._mark_started(ctx)
    payload = attachment_payload(config)
    result = RenderingResult("event-1", "xmpp-test", config.rooms[0], payload, {})
    try:
        with pytest.raises(AdapterSendError, match="timed out") as raised:
            await adapter.deliver(result)
        assert raised.value.transient is True
    finally:
        await state["storage"].close()


# ---------------------------------------------------------------------------
# Fake parity
# ---------------------------------------------------------------------------


async def test_declared_capability_carries_attachments(config):
    from medre.adapters.xmpp.adapter import CAPABILITIES

    assert CAPABILITIES.attachments is True


async def test_fake_load_deadline_keeps_the_permit(config):
    """The fake's stalled load holds its permit exactly like the live adapter."""
    started = threading.Event()
    release = threading.Event()
    content = StalledContent(
        StubContent(StoredAttachmentContent(FILE_SHA, 9, b"png-bytes")),
        started,
        release,
    )
    state, build = attachment_context(config, content=content)
    ctx = await build()
    ctx.attachments = single_permit_seam(ctx, content, 0.05)
    adapter = FakeXMPPAdapter(config.adapter_id, config)
    await adapter.start(ctx)
    payload = attachment_payload(config)
    result = RenderingResult("event-1", "xmpp-test", config.rooms[0], payload, {})
    try:
        with pytest.raises(AdapterSendError, match="timed out"):
            await adapter.deliver(result)
        assert await asyncio.to_thread(started.wait, 5.0)
        with pytest.raises(AttachmentTransferPermitTimeoutError):
            async with ctx.attachments.permits.acquire():
                pass
        release.set()
        deadline = time.monotonic() + 5.0
        while True:
            try:
                async with ctx.attachments.permits.acquire():
                    break
            except AttachmentTransferPermitTimeoutError:
                assert (
                    time.monotonic() < deadline
                ), "the fake's reaper never released the permit"
                await asyncio.sleep(0.05)
    finally:
        await state["storage"].close()


async def test_fake_delivery_timeout_is_transient(config):
    """The fake's retained-content load sits inside the seam transfer deadline."""

    class SlowContent:
        async def load_for_event(self, event_id, content_ref):
            await asyncio.sleep(1.0)

    state, build = attachment_context(config)
    ctx = await build()
    ctx.attachments = replace(
        ctx.attachments,
        policy=replace(ctx.attachments.policy, transfer_timeout_seconds=0.05),
        content=SlowContent(),
    )
    adapter = FakeXMPPAdapter(config.adapter_id, config)
    await adapter.start(ctx)
    payload = attachment_payload(config)
    result = RenderingResult("event-1", "xmpp-test", config.rooms[0], payload, {})
    try:
        with pytest.raises(AdapterSendError) as raised:
            await adapter.deliver(result)
        assert raised.value.transient is True
        assert adapter.delivered_attachments == []
        assert adapter.delivered_payloads == []
        assert adapter.diagnostics()["delivered"] == 0
    finally:
        await state["storage"].close()


async def test_fake_text_delivery_mirrors_the_real_handoff_claim(config):
    """The fake's handoff carries the real adapter's local-transport claim."""
    state, build = attachment_context(config)
    ctx = await build()
    adapter = FakeXMPPAdapter(config.adapter_id, config)
    await adapter.start(ctx)
    payload = {"to": config.rooms[0], "type": "groupchat", "body": "hello"}
    result = RenderingResult("event-1", "xmpp-test", config.rooms[0], payload, {})
    try:
        handoff = await adapter.deliver(result)
        assert handoff.disposition == "transport_handoff"
        assert handoff.confirmation_level == "local_transport"
        assert adapter.diagnostics()["delivered"] == 1
    finally:
        await state["storage"].close()


async def test_fake_delivery_records_the_measured_file_fact(config):
    """A successful file delivery counts like text and records measured facts."""
    state, build = attachment_context(
        config,
        content=StubContent(StoredAttachmentContent(FILE_SHA, 9, b"png-bytes")),
    )
    ctx = await build()
    adapter = FakeXMPPAdapter(config.adapter_id, config)
    await adapter.start(ctx)
    payload = attachment_payload(config)
    result = RenderingResult("event-1", "xmpp-test", config.rooms[0], payload, {})
    try:
        handoff = await adapter.deliver(result)
        assert handoff.disposition == "transport_handoff"
        assert handoff.confirmation_level == "local_transport"
        assert handoff.native_channel_id == config.rooms[0]
        assert adapter.delivered_attachments == [
            {
                "event_id": "event-1",
                "target": config.rooms[0],
                "content_ref": FILE_SHA,
                "filename": "Path report.png",
                "mime_type": "image/png",
                "size_bytes": 9,
                "url": f"fake-xmpp-attachment:{FILE_SHA}",
            }
        ]
        assert len(adapter.delivered_payloads) == 1
        assert adapter.diagnostics()["delivered"] == 1
    finally:
        await state["storage"].close()


async def test_fake_delivery_over_the_transfer_budget_is_permanent(config):
    """Retained bytes beyond the transfer budget refuse permanently, unrecorded."""
    state, build = attachment_context(
        config,
        content=StubContent(StoredAttachmentContent(FILE_SHA, 5000, b"x" * 5000)),
    )
    ctx = await build()
    adapter = FakeXMPPAdapter(config.adapter_id, config)
    await adapter.start(ctx)
    payload = attachment_payload(config)
    result = RenderingResult("event-1", "xmpp-test", config.rooms[0], payload, {})
    try:
        with pytest.raises(AdapterPermanentError):
            await adapter.deliver(result)
        assert adapter.delivered_attachments == []
        assert adapter.delivered_payloads == []
        assert adapter.diagnostics()["delivered"] == 0
    finally:
        await state["storage"].close()


async def test_fake_delivery_with_missing_content_is_permanent(config):
    """Missing retained content fails permanently through the fake seam."""
    state, build = attachment_context(
        config,
        content=StubContent(
            AttachmentContentUnavailableError("gone", reason="content_missing")
        ),
    )
    ctx = await build()
    adapter = FakeXMPPAdapter(config.adapter_id, config)
    await adapter.start(ctx)
    payload = attachment_payload(config)
    result = RenderingResult("event-1", "xmpp-test", config.rooms[0], payload, {})
    try:
        with pytest.raises(AdapterPermanentError):
            await adapter.deliver(result)
        assert adapter.delivered_attachments == []
        assert adapter.delivered_payloads == []
    finally:
        await state["storage"].close()
