"""Room references come from matched server echoes, never local stanza IDs."""

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock
from xml.etree.ElementTree import SubElement, fromstring

import pytest
from conftest import rendered
from medre.core.contracts.adapter import AdapterSendError

from medre.adapters.xmpp import connection as binding
from medre.adapters.xmpp.adapter import XMPPAdapter
from medre.adapters.xmpp.codec import CLIENT
from medre.adapters.xmpp.connection import SlixConnection

pytestmark = pytest.mark.xmpp_sdk


def echo(written, config, native_id="room-id"):
    stanza = fromstring(b"<stream xmlns='jabber:client'>" + written + b"</stream>")[0]
    stanza.set("from", config.rooms[0] + "/" + config.nickname)
    SubElement(
        stanza, "{urn:xmpp:sid:0}stanza-id", {"by": config.rooms[0], "id": native_id}
    )
    return stanza


@pytest.fixture
async def ready(config):
    received = []
    instance = SlixConnection(config, received.append)
    instance.ready.set_result(None)
    instance.trusted_rooms = frozenset(config.rooms)
    instance.client.transport = Mock()
    try:
        yield instance, received
    finally:
        instance.client.transport = None
        await instance.close()


def payload(config):
    return {"to": config.rooms[0], "type": "groupchat", "body": "café 🦉"}


async def test_room_echo_is_registered_before_write_and_not_promoted_to_ingress(
    config, ready
):
    instance, received = ready
    instance.client.transport.write.side_effect = lambda data: instance._message(
        SimpleNamespace(xml=echo(data, config))
    )
    assert await instance.send(payload(config)) == "room-id"
    assert not instance._echoes
    assert len(received) == 1  # Codec retains its separate own-echo suppression.
    from conftest import NOW

    from medre.adapters.xmpp.codec import XMPPCodec

    assert XMPPCodec(config).decode(received[0].stanza, timestamp=NOW) is None


@pytest.mark.parametrize(
    "change", ["sender", "origin", "room", "conflict", "body", "delay", "oversized"]
)
async def test_spoofed_delayed_or_contradictory_echo_cannot_assign_a_reference(
    config, ready, monkeypatch, change
):
    instance, _ = ready
    monkeypatch.setattr(binding, "MUC_ECHO_TIMEOUT_SECONDS", 0.01)

    def observe(data):
        stanza = echo(data, config)
        if change == "sender":
            stanza.set("from", config.rooms[0] + "/attacker")
        elif change == "origin":
            stanza.find("{urn:xmpp:sid:0}origin-id").set("id", "other")
        elif change == "room":
            stanza.find("{urn:xmpp:sid:0}stanza-id").set("by", "elsewhere@example.org")
        elif change == "conflict":
            SubElement(
                stanza,
                "{urn:xmpp:sid:0}stanza-id",
                {"by": config.rooms[0], "id": "different"},
            )
        elif change == "body":
            stanza.find(f"{{{CLIENT}}}body").text = "modified"
        elif change == "delay":
            SubElement(stanza, "{urn:xmpp:delay}delay")
        else:
            stanza.find("{urn:xmpp:sid:0}stanza-id").set("id", "x" * 1025)
        instance._message(SimpleNamespace(xml=stanza))

    instance.client.transport.write.side_effect = observe
    assert await instance.send(payload(config)) is None
    instance.client.transport.write.assert_called_once()
    assert not instance._echoes


@pytest.mark.parametrize(
    ("error_type", "condition"),
    [("wait", "resource-constraint"), ("cancel", "policy-violation")],
)
async def test_rate_limit_rejection_resolves_the_echo_as_retryable(
    config, ready, error_type, condition
):
    instance, _ = ready

    def reject(data):
        stanza = fromstring(b"<stream xmlns='jabber:client'>" + data + b"</stream>")[0]
        stanza.set("type", "error")
        stanza.set("from", config.rooms[0])
        for child in list(stanza):
            stanza.remove(child)  # Servers need not echo the rejected payload.
        error = SubElement(stanza, f"{{{CLIENT}}}error", {"type": error_type})
        SubElement(error, "{urn:ietf:params:xml:ns:xmpp-stanzas}" + condition)
        instance._message(SimpleNamespace(xml=stanza))

    instance.client.transport.write.side_effect = reject
    with pytest.raises(AdapterSendError) as raised:
        await instance.send(payload(config))
    assert raised.value.transient is True
    assert condition in str(raised.value)
    assert not instance._echoes
    instance.client.transport.write.assert_called_once()


async def test_rate_limit_condition_is_resolved_despite_a_leading_text_child(
    config, ready
):
    """A ``<text/>`` ahead of the defined condition must not hide the rejection.

    RFC 6120 permits a ``<text/>`` child in an error stanza and XEP-0086 only
    recommends condition-before-text ordering, so resolving the echo may not
    depend on the element order the server happens to send.
    """
    instance, _ = ready

    def reject(data):
        stanza = fromstring(b"<stream xmlns='jabber:client'>" + data + b"</stream>")[0]
        stanza.set("type", "error")
        stanza.set("from", config.rooms[0])
        for child in list(stanza):
            stanza.remove(child)  # Servers need not echo the rejected payload.
        error = SubElement(stanza, f"{{{CLIENT}}}error", {"type": "wait"})
        text = SubElement(error, "{urn:ietf:params:xml:ns:xmpp-stanzas}text")
        text.text = "too many messages"
        SubElement(error, "{urn:ietf:params:xml:ns:xmpp-stanzas}resource-constraint")
        instance._message(SimpleNamespace(xml=stanza))

    instance.client.transport.write.side_effect = reject
    with pytest.raises(AdapterSendError) as raised:
        await instance.send(payload(config))
    assert raised.value.transient is True
    assert "resource-constraint" in str(raised.value)
    assert not instance._echoes
    instance.client.transport.write.assert_called_once()


async def test_rate_limited_send_surfaces_transient_at_the_deliver_boundary(
    config, ready
):
    """The adapter's delivery boundary propagates the rate-limit rejection.

    ``deliver`` passes the transient ``AdapterSendError`` the real
    connection resolves through to core's delivery planning, instead of
    recording a handoff confirmation; core classifies the retry from that
    flag at exactly this boundary.
    """
    instance, _ = ready
    adapter = XMPPAdapter(config)
    adapter.session = instance

    def reject(data):
        stanza = fromstring(b"<stream xmlns='jabber:client'>" + data + b"</stream>")[0]
        stanza.set("type", "error")
        stanza.set("from", config.rooms[0])
        for child in list(stanza):
            stanza.remove(child)  # Servers need not echo the rejected payload.
        error = SubElement(stanza, f"{{{CLIENT}}}error", {"type": "wait"})
        SubElement(error, "{urn:ietf:params:xml:ns:xmpp-stanzas}resource-constraint")
        instance._message(SimpleNamespace(xml=stanza))

    instance.client.transport.write.side_effect = reject
    try:
        with pytest.raises(AdapterSendError) as raised:
            await adapter.deliver(rendered())
        assert raised.value.transient is True
        assert "resource-constraint" in str(raised.value)
        assert not instance._echoes
    finally:
        instance.client.transport = None
        await instance.close()


@pytest.mark.parametrize("reply", ["silence", "other-rejection"])
async def test_missing_or_unratable_rejection_still_times_out(
    config, ready, monkeypatch, reply
):
    instance, _ = ready
    monkeypatch.setattr(binding, "MUC_ECHO_TIMEOUT_SECONDS", 0.01)

    def observe(data):
        if reply == "silence":
            return
        stanza = fromstring(b"<stream xmlns='jabber:client'>" + data + b"</stream>")[0]
        stanza.set("type", "error")
        stanza.set("from", config.rooms[0])
        for child in list(stanza):
            stanza.remove(child)
        error = SubElement(stanza, f"{{{CLIENT}}}error", {"type": "cancel"})
        SubElement(error, "{urn:ietf:params:xml:ns:xmpp-stanzas}service-unavailable")
        instance._message(SimpleNamespace(xml=stanza))

    instance.client.transport.write.side_effect = observe
    assert await instance.send(payload(config)) is None
    instance.client.transport.write.assert_called_once()
    assert not instance._echoes


async def test_unadvertised_room_never_records_the_local_id(config, ready):
    instance, _ = ready
    instance.trusted_rooms = frozenset()
    assert await instance.send(payload(config)) is None
    instance.client.transport.write.assert_called_once()
    assert not instance._echoes


async def test_direct_handoff_keeps_its_own_origin_namespace(config, ready):
    instance, _ = ready
    native_id = await instance.send(
        {"to": config.peers[0], "type": "chat", "body": "direct"}
    )
    written = instance.client.transport.write.call_args.args[0]
    stanza = fromstring(b"<stream xmlns='jabber:client'>" + written + b"</stream>")[0]
    assert (
        stanza.get("id")
        == stanza.find("{urn:xmpp:sid:0}origin-id").get("id")
        == native_id
    )


@pytest.mark.parametrize("operation", ["cancel", "disconnect"])
async def test_pending_wait_releases_ownership_on_cancellation_or_disconnect(
    config, ready, operation
):
    instance, _ = ready
    written = asyncio.Event()
    instance.client.transport.write.side_effect = lambda _: written.set()
    task = asyncio.create_task(instance.send(payload(config)))
    await asyncio.wait_for(written.wait(), 1)
    if operation == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        instance._disconnected(None)
        assert await asyncio.wait_for(task, 1) is None
    assert not instance._echoes


async def test_capacity_exhaustion_does_not_block_or_invent_failed_handoff(
    config, ready, monkeypatch
):
    instance, _ = ready
    monkeypatch.setattr(binding, "MAX_PENDING_ECHOES", 1)
    written = asyncio.Event()
    data = []

    def capture(value):
        data.append(value)
        written.set()

    instance.client.transport.write.side_effect = capture
    first = asyncio.create_task(instance.send(payload(config)))
    await asyncio.wait_for(written.wait(), 1)
    assert await instance.send(payload(config)) is None
    instance._message(SimpleNamespace(xml=echo(data[0], config)))
    assert await first == "room-id"
    assert not instance._echoes


async def test_unstyled_control_is_serialized_separately_from_literal_body(
    config, ready
):
    instance, _ = ready
    request = {
        "to": config.peers[0],
        "type": "chat",
        "body": "*literal*",
        "unstyled": "true",
    }
    assert await instance.send(request)
    wire = instance.client.transport.write.call_args.args[0]
    message = fromstring(b"<stream xmlns='jabber:client'>" + wire + b"</stream>")[0]
    assert message.find(f"{{{CLIENT}}}body").text == "*literal*"
    assert message.find("{urn:xmpp:styling:0}unstyled") is not None
