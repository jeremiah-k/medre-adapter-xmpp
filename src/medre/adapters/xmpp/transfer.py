"""Bounded attachment byte transfer for HTTP-referenced XMPP files.

XEP-0363 uploads and XEP-0066 references carry files at plain HTTP(S)
URLs; the bytes cross this adapter only as bounded transfers the runtime
attachment seam budgets. The URL is the only XMPP-visible handle, so
size, deadline and concurrency limits apply to the adapter's own fetch,
never to the server's storage.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from dataclasses import dataclass
from mimetypes import guess_type
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit

MAX_ATTACHMENT_URL_BYTES = 2048
MAX_ATTACHMENT_FILENAME_BYTES = 255
DEFAULT_ATTACHMENT_MIME_TYPE = "application/octet-stream"
MAX_ATTACHMENT_REDIRECT_HOPS = 10

_HTTP_SCHEMES = frozenset({"http", "https"})
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
# Every range an inbound attachment fetch must never reach: unspecified,
# private-use, shared-address, loopback, link-local, benchmarking,
# reserved, and multicast space, for both address families.
_FORBIDDEN_ATTACHMENT_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "240.0.0.0/4",
        "::/128",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
        "ff00::/8",
    )
)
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


def _forbidden_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return any(address in network for network in _FORBIDDEN_ATTACHMENT_NETWORKS)


def _destination_forbidden(host: str, allowed_hosts: frozenset[str]) -> bool:
    """Whether one URL host may not serve an inbound attachment reference.

    An exact allowlist match wins first. IP literals are checked against
    the forbidden-range table; bare hostnames defer to fetch-time
    resolution, so the literal check alone never admits or refuses them.
    """
    normalized = host.lower()
    if normalized in allowed_hosts:
        return False
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError:
        return False
    return _forbidden_address(address)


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


def parse_attachment_url(
    raw: object, *, allowed_hosts: frozenset[str] = frozenset()
) -> AttachmentCandidate | None:
    """Validate one source attachment URL and derive its descriptor facts.

    Returns ``None`` for anything that is not a bounded HTTP(S) URL with
    XML-safe text whose host is neither a forbidden-range IP literal nor
    outside the exact allowlist when one is configured: such a reference
    is never an attachment, and ordinary message rules apply to the
    stanza instead. Bare hostnames pass here and are resolved under the
    same guard when the bytes are fetched.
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
    if _destination_forbidden(parts.hostname or "", allowed_hosts):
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


class _ValidatedResolver:
    """Serve the connector only addresses the forbidden-range table admits.

    aiohttp consults this resolver when it opens each connection, so a
    DNS rotation between the pre-connect check and the connect cannot
    rebind an attachment fetch to a forbidden address. The signature
    mirrors ``aiohttp.AbstractResolver``.
    """

    def __init__(self, allowed_hosts: frozenset[str]) -> None:
        self._allowed_hosts = allowed_hosts

    async def resolve(
        self,
        host: str,
        port: int = 0,
        family: Any = None,
        traces: Any = None,
    ) -> list[dict[str, Any]]:
        del traces
        return await _validated_addresses(host, port, self._allowed_hosts, family)

    async def close(self) -> None:
        return None


async def _validated_addresses(
    host: str,
    port: int | None,
    allowed_hosts: frozenset[str],
    family: Any = None,
) -> list[dict[str, Any]]:
    """Resolve one host, refusing any address inside a forbidden network.

    The returned entries carry the ``aiohttp.AbstractResolver`` result
    shape so the connector can only ever connect to a validated address.
    """
    options = {} if family is None else {"family": family}
    infos = await asyncio.get_running_loop().getaddrinfo(
        host, port, type=socket.SOCK_STREAM, **options
    )
    for info in infos:
        if host.lower() not in allowed_hosts and _forbidden_address(
            ipaddress.ip_address(info[4][0])
        ):
            raise AttachmentTransferError(
                "attachment host resolved into a forbidden network",
                reason="fetch_exhausted",
            )
    return [_resolve_result(host, info) for info in infos]


def _resolve_result(host: str, info: tuple[Any, ...]) -> dict[str, Any]:
    """Map one ``getaddrinfo`` record to the connector's address shape."""
    family, _type, proto, _canonical, address = info
    resolved_host, port = address[:2]
    return {
        "hostname": host,
        "host": resolved_host,
        "port": port,
        "family": family,
        "proto": proto,
        "flags": socket.AI_NUMERICHOST | socket.AI_NUMERICSERV,
    }


async def fetch_attachment_bytes(
    url: str, *, max_bytes: int, allowed_hosts: frozenset[str] = frozenset()
) -> bytes:
    """Fetch an attachment URL under a hard byte bound and a host guard.

    A ``Content-Length`` beyond *max_bytes* refuses before the body is
    read; a body that grows past the bound is cut off mid-read. Both are
    ``"oversized"`` refusals. Network, HTTP and payload failures are
    ``"fetch_exhausted"``. The caller owns the deadline and the transfer
    permit; nothing here allocates unbounded buffering beyond one chunk.

    The URL, its resolved addresses and every redirect hop are checked
    against the forbidden-range table before any connection, and the
    connector pins connections to that validated resolution. Redirects
    are followed manually with the same checks re-run per hop, bounded
    to *MAX_ATTACHMENT_REDIRECT_HOPS*.
    """
    from aiohttp import ClientError, ClientSession, TCPConnector

    candidate = parse_attachment_url(url, allowed_hosts=allowed_hosts)
    if candidate is None:
        raise AttachmentTransferError(
            "attachment URL is not an admissible reference",
            reason="fetch_exhausted",
        )
    resolver = _ValidatedResolver(frozenset(allowed_hosts))
    try:
        async with ClientSession(
            headers={"User-Agent": "medre-adapter-xmpp"},
            connector=TCPConnector(resolver=resolver),
        ) as session:
            current = url
            for _hop in range(MAX_ATTACHMENT_REDIRECT_HOPS + 1):
                candidate = parse_attachment_url(current, allowed_hosts=allowed_hosts)
                if candidate is None:
                    raise AttachmentTransferError(
                        "attachment redirect left the admissible hosts",
                        reason="fetch_exhausted",
                    )
                parts = urlsplit(current)
                try:
                    port = parts.port
                except ValueError as error:
                    raise AttachmentTransferError(
                        "attachment URL carries an invalid port",
                        reason="fetch_exhausted",
                    ) from error
                await _validated_addresses(
                    parts.hostname or "", port, frozenset(allowed_hosts)
                )
                async with session.get(current, allow_redirects=False) as response:
                    location = response.headers.get("Location")
                    if response.status in _REDIRECT_STATUSES and location:
                        current = urljoin(current, location)
                        continue
                    if response.status >= 400:
                        raise AttachmentTransferError(
                            f"attachment fetch returned HTTP {response.status}",
                            reason="fetch_exhausted",
                        )
                    declared = response.headers.get("Content-Length")
                    if (
                        declared is not None
                        and declared.isascii()
                        and declared.isdecimal()
                    ):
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
            raise AttachmentTransferError(
                "attachment redirect hop budget exhausted",
                reason="fetch_exhausted",
            )
    except AttachmentTransferError:
        raise
    except (ClientError, OSError) as error:
        raise AttachmentTransferError(
            f"attachment fetch failed: {type(error).__name__}",
            reason="fetch_exhausted",
        ) from error
    finally:
        await resolver.close()


__all__ = [
    "DEFAULT_ATTACHMENT_MIME_TYPE",
    "MAX_ATTACHMENT_FILENAME_BYTES",
    "MAX_ATTACHMENT_URL_BYTES",
    "AttachmentCandidate",
    "AttachmentTransferError",
    "fetch_attachment_bytes",
    "parse_attachment_url",
]
