"""Exact mutation, reaction, and XHTML-IM admission boundaries."""

from xml.etree.ElementTree import SubElement, fromstring

import pytest
from conftest import NOW, stanza

from medre.adapters.xmpp.codec import XMPPCodec

XHTML_IM_NS = "http://jabber.org/protocol/xhtml-im"
XHTML_NS = "http://www.w3.org/1999/xhtml"


def decode(config, message):
    return XMPPCodec(config).decode(
        message, timestamp=NOW, trusted_rooms=frozenset(config.rooms)
    )


def add_xhtml(message):
    html = SubElement(message, f"{{{XHTML_IM_NS}}}html")
    body = SubElement(html, f"{{{XHTML_NS}}}body")
    paragraph = SubElement(body, f"{{{XHTML_NS}}}p")
    paragraph.text = "XHTML lead "
    SubElement(paragraph, f"{{{XHTML_NS}}}strong").text = "strong"
    link = SubElement(
        paragraph, f"{{{XHTML_NS}}}a", {"href": "https://example.org/target"}
    )
    link.text = "link"
    SubElement(
        paragraph,
        f"{{{XHTML_NS}}}img",
        {"src": "https://example.org/image.png", "alt": "image"},
    )
    return message


@pytest.mark.parametrize(
    "elements",
    [
        pytest.param(
            ("<replace xmlns='urn:xmpp:message-correct:0' id='original'/>",),
            id="xep-0308-correction",
        ),
        pytest.param(
            ("<retract xmlns='urn:xmpp:message-retract:0' id='original'/>",),
            id="xep-0424-retract-v0",
        ),
        pytest.param(
            (
                "<retract xmlns='urn:xmpp:message-retract:1' id='original'>"
                "<reason>Sent to the wrong person</reason></retract>",
                "<fallback xmlns='urn:xmpp:fallback:0' "
                "for='urn:xmpp:message-retract:1'/>",
            ),
            id="xep-0424-retract-v1-with-fallback",
        ),
        pytest.param(
            (
                "<retracted xmlns='urn:xmpp:message-retract:0' "
                "id='original' stamp='2026-11-12T00:00:00Z'/>",
            ),
            id="xep-0424-tombstone-v0",
        ),
        pytest.param(
            (
                "<retracted xmlns='urn:xmpp:message-retract:1' "
                "id='original' stamp='2026-11-12T00:00:00Z'/>",
            ),
            id="xep-0424-tombstone-v1",
        ),
        pytest.param(
            (
                "<retracted xmlns='urn:xmpp:message-retract:1' "
                "id='original' stamp='2026-11-12T00:00:00Z'>"
                "<moderated xmlns='urn:xmpp:message-moderate:1' "
                "by='room@conference.example.org/mod'>"
                "<occupant-id xmlns='urn:xmpp:occupant-id:0' id='moderator'/></moderated>"
                "</retracted>",
            ),
            id="xep-0425-moderated-tombstone",
        ),
        pytest.param(
            (
                "<apply-to xmlns='urn:xmpp:fasten:0' id='origin-id-1'>"
                "<replace xmlns='urn:xmpp:message-correct:0' id='original'/>"
                "<external name='body'/></apply-to>",
            ),
            id="xep-0422-fastening",
        ),
        pytest.param(
            (
                "<reactions xmlns='urn:xmpp:reactions:0' id='original'>"
                "<reaction>👋</reaction><reaction>🐢</reaction></reactions>",
            ),
            id="xep-0444-reactions-set",
        ),
        pytest.param(
            ("<reactions xmlns='urn:xmpp:reactions:0' id='original'/>",),
            id="xep-0444-reactions-remove",
        ),
    ],
)
@pytest.mark.parametrize("conversation", ["groupchat", "chat"])
def test_mutation_and_reaction_stanzas_never_become_fresh_text(
    config, conversation, elements
):
    if conversation == "groupchat":
        message = stanza(body="compatibility body")
    else:
        message = stanza(
            sender=config.peers[0] + "/phone", body="compatibility body", kind="chat"
        )
    for element in elements:
        message.append(fromstring(element))
    assert decode(config, message) is None


def test_xhtml_im_alternative_body_is_never_interpreted(config):
    message = add_xhtml(stanza(body="plain body"))
    event = decode(config, message)
    assert event.payload == {"body": "plain body"}


@pytest.mark.parametrize("conversation", ["groupchat", "chat"])
def test_xhtml_only_stanza_is_not_admitted(config, conversation):
    if conversation == "groupchat":
        message = stanza(body=None)
    else:
        message = stanza(sender=config.peers[0] + "/phone", body=None, kind="chat")
    assert decode(config, add_xhtml(message)) is None


def test_xhtml_like_plain_body_text_remains_literal(config):
    body = "<b>literal</b> & <img src='https://example.org/image.png'/>"
    event = decode(config, stanza(body=body))
    assert event.payload == {"body": body}
