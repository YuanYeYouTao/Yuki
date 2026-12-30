"""Yuki-only DNS-over-HTTPS answers for public page reading (RFC 8484).

A local resolver behind a fake-IP proxy (Clash/mihomo/Surge TUN) answers every
name with a virtual address. Page reading still pins each hop to an address it
validated as public, so it needs the real answer; this asks one configured DoH
endpoint for it without changing the host's DNS or any other Yuki traffic.
"""

from __future__ import annotations

import asyncio
import ipaddress
import secrets
import struct
from collections.abc import Callable

import httpx

from yuki.gateway.media import MediaResolutionError

_A, _AAAA = 1, 28


def _query(host: str, record: int) -> bytes:
    labels = b"".join(
        bytes((len(label),)) + label for label in (part.encode("ascii") for part in host.split("."))
    )
    # ID, flags (RD), QDCOUNT=1; the question; QTYPE, QCLASS=IN.
    return (
        struct.pack(">HHHHHH", secrets.randbits(16), 0x0100, 1, 0, 0, 0)
        + labels
        + b"\x00"
        + struct.pack(">HH", record, 1)
    )


def _skip_name(message: bytes, offset: int) -> int:
    while True:
        length = message[offset]
        if length & 0xC0 == 0xC0:
            return offset + 2
        offset += 1
        if not length:
            return offset
        offset += length


def _answers(message: bytes, record: int) -> tuple[str, ...]:
    _id, flags, questions, answers, _ns, _ar = struct.unpack_from(">HHHHHH", message)
    rcode = flags & 0x000F
    if rcode == 3:  # NXDOMAIN
        return ()
    if rcode:
        raise ValueError(f"rcode {rcode}")
    offset = 12
    for _ in range(questions):
        offset = _skip_name(message, offset) + 4
    found = []
    for _ in range(answers):
        offset = _skip_name(message, offset)
        kind, _klass, _ttl, length = struct.unpack_from(">HHIH", message, offset)
        offset += 10
        data = message[offset : offset + length]
        offset += length
        # CNAME answers precede the addresses of their target in the same reply.
        if kind == record and kind == _A and length == 4:
            found.append(str(ipaddress.IPv4Address(data)))
        elif kind == record and kind == _AAAA and length == 16:
            found.append(str(ipaddress.IPv6Address(data)))
    return tuple(found)


class DohResolver:
    """Resolve A and AAAA through one operator-configured DoH URL."""

    def __init__(self, url: str, *, timeout_seconds: float | Callable[[], float]) -> None:
        self.url = url
        # The endpoint is operator configuration, reached like other Yuki HTTP
        # (standard proxies and CA settings); its answers are still validated.
        self._timeout = timeout_seconds
        self._client = httpx.AsyncClient(trust_env=True)

    async def _lookup(self, host: str, record: int) -> tuple[str, ...]:
        response = await self._client.post(
            self.url,
            content=_query(host, record),
            timeout=self._timeout() if callable(self._timeout) else self._timeout,
            headers={
                "Content-Type": "application/dns-message",
                "Accept": "application/dns-message",
            },
        )
        response.raise_for_status()
        return _answers(response.content, record)

    async def resolve(self, host: str) -> tuple[str, ...]:
        try:
            ipv4, ipv6 = await asyncio.gather(self._lookup(host, _A), self._lookup(host, _AAAA))
        except (httpx.HTTPError, ValueError, struct.error, IndexError) as exc:
            # Keep the category; the endpoint, its reply and proxy are not exposed.
            raise MediaResolutionError("dns_failed", "DoH 解析失败") from exc
        return (*ipv4, *ipv6)

    async def close(self) -> None:
        await self._client.aclose()
