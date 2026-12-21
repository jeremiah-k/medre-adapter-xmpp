"""Pinned Slixmpp upload and out-of-band reference behavior; no network."""

import pytest
from medre.core.contracts.adapter import AdapterSendError

from medre.adapters.xmpp.connection import SlixConnection

pytestmark = pytest.mark.xmpp_sdk


def connection(config):
    return SlixConnection(config, lambda _: None)


async def refuse_upload(config, error, monkeypatch):
    connection_ = connection(config)
    client = connection_.client
    client.init_plugins()
    connection_.ready.set_result(None)

    async def failing(*args, **kwargs):
        raise error

    monkeypatch.setattr(client.plugin["xep_0363"], "upload_file", failing)
    try:
        await connection_.upload_file(b"bytes", filename="f.png", mime_type="image/png")
    finally:
        await connection_.close()


async def test_native_connection_registers_the_upload_plugin(config):
    connection_ = connection(config)
    assert "xep_0363" in connection_.client.plugin
    upload = connection_.client.plugin["xep_0363"]
    assert callable(upload.upload_file)
    assert callable(upload.request_slot)
    await connection_.close()


async def test_upload_service_absence_is_permanent(config, monkeypatch):
    from slixmpp.plugins.xep_0363 import UploadServiceNotFound

    with pytest.raises(AdapterSendError) as failure:
        await refuse_upload(config, UploadServiceNotFound(), monkeypatch)
    assert failure.value.transient is False


async def test_server_size_refusal_is_permanent(config, monkeypatch):
    from slixmpp.plugins.xep_0363 import FileTooBig

    with pytest.raises(AdapterSendError) as failure:
        await refuse_upload(config, FileTooBig(5000, 100), monkeypatch)
    assert failure.value.transient is False


async def test_upload_http_failure_is_transient(config, monkeypatch):
    from slixmpp.plugins.xep_0363 import HTTPError

    with pytest.raises(AdapterSendError) as failure:
        await refuse_upload(config, HTTPError(502, "bad gateway"), monkeypatch)
    assert failure.value.transient is True


async def test_upload_transport_failure_is_transient(config, monkeypatch):
    from aiohttp import ServerDisconnectedError

    with pytest.raises(AdapterSendError) as failure:
        await refuse_upload(config, ServerDisconnectedError(), monkeypatch)
    assert failure.value.transient is True
    assert "ServerDisconnectedError" in str(failure.value)


async def test_upload_slot_timeout_is_transient(config, monkeypatch):
    from slixmpp.exceptions import IqTimeout

    with pytest.raises(AdapterSendError):
        await refuse_upload(config, IqTimeout(None), monkeypatch)


@pytest.mark.parametrize(
    "condition,etype,transient",
    [
        ("resource-constraint", "wait", True),
        ("policy-violation", "cancel", True),
        ("not-authorized", "cancel", False),
        ("internal-server-error", "wait", True),
    ],
)
async def test_slot_refusals_follow_stanza_error_types(
    config, monkeypatch, condition, etype, transient
):
    from slixmpp.exceptions import IqError

    class SlotRefusal(IqError):
        """The condition and stanza error type a raised IqError carries."""

        def __init__(self, condition: str, etype: str) -> None:
            self.condition = condition
            self.etype = etype
            self.iq = None

    connection_ = connection(config)
    client = connection_.client
    client.init_plugins()
    connection_.ready.set_result(None)

    async def failing(*args, **kwargs):
        raise SlotRefusal(condition, etype)

    monkeypatch.setattr(client.plugin["xep_0363"], "upload_file", failing)
    try:
        with pytest.raises(AdapterSendError) as failure:
            await connection_.upload_file(b"bytes", filename=None, mime_type=None)
        assert failure.value.transient is transient
    finally:
        await connection_.close()


async def test_file_send_references_the_url_out_of_band(config):
    from unittest.mock import Mock
    from xml.etree.ElementTree import fromstring

    connection_ = connection(config)
    client = connection_.client
    transport = Mock()
    client.transport = transport
    connection_.ready.set_result(None)
    url = "https://upload.example.org/get/report.png"
    native_id = await connection_.send_file(config.rooms[0], "groupchat", url)
    written = transport.write.call_args.args[0]
    root = fromstring(b"<stream xmlns='jabber:client'>" + written + b"</stream>")[0]
    assert root.find("{jabber:client}body").text == url
    oob = root.find("{jabber:x:oob}x/{jabber:x:oob}url")
    assert oob is not None and oob.text == url
    assert root.find("{urn:xmpp:sid:0}origin-id").get("id") == root.attrib["id"]
    assert native_id is None  # echo correlation is pending, never claimed
    client.transport = None
    await connection_.close()


async def test_file_send_carries_the_active_chatstate(config):
    from unittest.mock import Mock
    from xml.etree.ElementTree import fromstring

    connection_ = connection(config)
    client = connection_.client
    transport = Mock()
    client.transport = transport
    connection_._typing_states[config.rooms[0]] = "composing"
    connection_.ready.set_result(None)
    await connection_.send_file(
        config.rooms[0], "groupchat", "https://upload.example.org/get/report.png"
    )
    written = transport.write.call_args.args[0]
    root = fromstring(b"<stream xmlns='jabber:client'>" + written + b"</stream>")[0]
    chatstate = root.find("{http://jabber.org/protocol/chatstates}active")
    assert chatstate is not None
    assert connection_._typing_states[config.rooms[0]] == "active"
    client.transport = None
    await connection_.close()


async def test_file_send_embeds_the_decodable_bridge_context(config):
    from unittest.mock import Mock
    from xml.etree.ElementTree import fromstring

    from conftest import NOW, stanza
    from medre.core.rendering.bridge_context import build_bridge_context

    from medre.adapters.xmpp.bridge_context import encode_context
    from medre.adapters.xmpp.codec import XMPPCodec

    event = XMPPCodec(config).decode(stanza(), timestamp=NOW)
    context = encode_context(build_bridge_context(event))
    assert context is not None
    connection_ = connection(config)
    client = connection_.client
    transport = Mock()
    client.transport = transport
    connection_.ready.set_result(None)
    await connection_.send_file(
        config.peers[0],
        "chat",
        "https://upload.example.org/get/report.png",
        bridge_context=context,
    )
    written = transport.write.call_args.args[0]
    root = fromstring(b"<stream xmlns='jabber:client'>" + written + b"</stream>")[0]
    assert root.find("{urn:medre:bridge-context:1}context") is not None
    client.transport = None
    await connection_.close()


async def test_file_send_without_context_omits_the_extension(config):
    from unittest.mock import Mock
    from xml.etree.ElementTree import fromstring

    connection_ = connection(config)
    client = connection_.client
    transport = Mock()
    client.transport = transport
    connection_.ready.set_result(None)
    await connection_.send_file(
        config.peers[0], "chat", "https://upload.example.org/get/report.png"
    )
    written = transport.write.call_args.args[0]
    root = fromstring(b"<stream xmlns='jabber:client'>" + written + b"</stream>")[0]
    assert root.find("{urn:medre:bridge-context:1}context") is None
    client.transport = None
    await connection_.close()


async def test_direct_file_send_returns_the_native_id(config):
    from unittest.mock import Mock

    connection_ = connection(config)
    client = connection_.client
    transport = Mock()
    client.transport = transport
    connection_.ready.set_result(None)
    native_id = await connection_.send_file(
        config.peers[0], "chat", "https://upload.example.org/get/report.png"
    )
    assert native_id is not None
    client.transport = None
    await connection_.close()
