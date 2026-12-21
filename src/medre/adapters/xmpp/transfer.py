"""Bounded attachment byte transfer for HTTP-referenced XMPP files.

XEP-0363 uploads and XEP-0066 references carry files at plain HTTP(S)
URLs; the bytes cross this adapter only as bounded transfers the runtime
attachment seam budgets. The URL is the only XMPP-visible handle, so
size, deadline and concurrency limits apply to the adapter's own fetch,
never to the server's storage.
"""

from __future__ import annotations

from dataclasses import dataclass
from mimetypes import guess_type
from urllib.parse import unquote, urlsplit

MAX_ATTACHMENT_URL_BYTES = 2048
MAX_ATTACHMENT_FILENAME_BYTES = 255
DEFAULT_ATTACHMENT_MIME_TYPE = "application/octet-stream"

_HTTP_SCHEMES = frozenset({"http", "https"})
_MIME_KIND_PREFIXES = (
    ("image/", "image"),
    ("audio/", "audio"),
    ("video/", "video"),
)


class AttachmentTransferError(Exception):
    """A bounded attachment transfer was refused or failed.

    ``reason`` is a stable secret-free code from the canonical
    unavailable-reason vocabulary: ``"oversized"`` when the source
    declared or delivered more bytes than the policy allows, and
    ``"fetch_exhausted"`` when the transfer could not complete.
    """

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class AttachmentCandidate:
    """A bounded HTTP(S) attachment reference and its derived metadata."""

    url: str
    filename: str | None
    mime_type: str | None
    kind: str


def _xml_safe(value: str) -> bool:
    """Whether text serializes as XML 1.0 character data without repair."""
    return all(
        c in "\t\n\r"
        or (
            ord(c) != 0x7F
            and (
                0x20 <= ord(c) <= 0xD7FF
                or 0xE000 <= ord(c) <= 0xFFFD
                or 0x10000 <= ord(c) <= 0x10FFFF
            )
        )
        for c in value
    )


def _kind_for_mime(mime_type: str | None) -> str:
    if mime_type is not None:
        for prefix, kind in _MIME_KIND_PREFIXES:
            if mime_type.startswith(prefix):
                return kind
    return "file"


def parse_attachment_url(raw: object) -> AttachmentCandidate | None:
    """Validate one source attachment URL and derive its descriptor facts.

    Returns ``None`` for anything that is not a bounded HTTP(S) URL with
    XML-safe text: such a reference is never an attachment, and ordinary
    message rules apply to the stanza instead.
    """
    if not isinstance(raw, str):
        return None
    url = raw.strip()
    if not url or len(url.encode("utf-8")) > MAX_ATTACHMENT_URL_BYTES:
        return None
    if any(ord(c) < 0x21 or ord(c) == 0x7F for c in url):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        # Malformed URL syntax (an unterminated IPv6 literal, for example)
        # is never an attachment; ordinary message rules apply instead.
        return None
    if parts.scheme.lower() not in _HTTP_SCHEMES or not parts.netloc:
        return None
    filename = unquote(parts.path.rpartition("/")[2]).strip()
    if (
        not filename
        or len(filename.encode("utf-8")) > MAX_ATTACHMENT_FILENAME_BYTES
        or not _xml_safe(filename)
        or "/" in filename
        or filename in {".", ".."}
    ):
        filename = None
    mime_type = guess_type(filename)[0] if filename is not None else None
    return AttachmentCandidate(
        url=url,
        filename=filename,
        mime_type=mime_type,
        kind=_kind_for_mime(mime_type),
    )


async def fetch_attachment_bytes(url: str, *, max_bytes: int) -> bytes:
    """Fetch an attachment URL under a hard byte bound.

    A ``Content-Length`` beyond *max_bytes* refuses before the body is
    read; a body that grows past the bound is cut off mid-read. Both are
    ``"oversized"`` refusals. Network, HTTP and payload failures are
    ``"fetch_exhausted"``. The caller owns the deadline and the transfer
    permit; nothing here allocates unbounded buffering beyond one chunk.
    """
    from aiohttp import ClientError, ClientSession

    try:
        async with ClientSession(
            headers={"User-Agent": "medre-adapter-xmpp"}
        ) as session:
            async with session.get(url) as response:
                if response.status >= 400:
                    raise AttachmentTransferError(
                        f"attachment fetch returned HTTP {response.status}",
                        reason="fetch_exhausted",
                    )
                declared = response.headers.get("Content-Length")
                if declared is not None and declared.isascii() and declared.isdecimal():
                    if int(declared) > max_bytes:
                        raise AttachmentTransferError(
                            "attachment exceeds the configured byte budget",
                            reason="oversized",
                        )
                chunks: list[bytes] = []
                received = 0
                async for chunk in response.content.iter_chunked(65536):
                    received += len(chunk)
                    if received > max_bytes:
                        raise AttachmentTransferError(
                            "attachment exceeds the configured byte budget",
                            reason="oversized",
                        )
                    chunks.append(chunk)
                return b"".join(chunks)
    except AttachmentTransferError:
        raise
    except (ClientError, OSError) as error:
        raise AttachmentTransferError(
            f"attachment fetch failed: {type(error).__name__}",
            reason="fetch_exhausted",
        ) from error


__all__ = [
    "DEFAULT_ATTACHMENT_MIME_TYPE",
    "MAX_ATTACHMENT_FILENAME_BYTES",
    "MAX_ATTACHMENT_URL_BYTES",
    "AttachmentCandidate",
    "AttachmentTransferError",
    "fetch_attachment_bytes",
    "parse_attachment_url",
]
