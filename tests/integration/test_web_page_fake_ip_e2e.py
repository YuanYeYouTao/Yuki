"""read_webpage behind a fake-IP resolver, with the stage of every failure (#875).

Failure cases, written before the change:

* R1 a public page whose local DNS answer is a proxy virtual address (198.18.0.0/15)
  is refused before any HTTP, with no usable reason and no Yuki-only way out;
* R2 a configured DoH answer is trusted without the public-address check, or the
  proxy virtual range is treated as public, or a private DoH answer is connected;
* R3 a redirecting citation skips per-hop resolution and validation;
* R4 DNS failure, non-public address, timeout, HTTP refusal, unsupported content
  and an empty body all read as the same "download failed";
* R5 an error text carries the URL, response body or proxy setting;
* R6 public pages with ordinary answers change behaviour or start querying DoH.

Real sockets on loopback: an HTTP CONNECT proxy, a TLS origin (trusted test CA)
and a DoH endpoint speaking RFC 8484 wire format; the system resolver is replaced
by a scripted table. Each case records whether the transport was entered, the
error code and whether text was obtained. Artifact:
``test-results/web-page-fake-ip-e2e.json``. ``test_live_public_pages`` repeats a
fixed public sample on this machine's real resolver (opt-in, no paid call).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import ssl
import struct
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
import pytest_asyncio
import trustme

from yuki.media import resolver as media_resolver
from yuki.web import doh as doh_module
from yuki.web.base import WebSearchError
from yuki.web.bridge_state import BridgeState
from yuki.web.page_extractor import DirectPageExtractor

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results" / "web-page-fake-ip-e2e.json"
LIVE_ARTIFACT = ROOT / "test-results" / "web-page-fake-ip-live.json"
DOH_URL = "https://doh.test/dns-query"
HOSTS = ("origin.example", "fake.example", "hop.example", "leak.example", "bad-doh.example")
PUBLIC = {"1.1.1.1", "8.8.8.8"}
_PROXY_ENV = ("http_proxy", "https_proxy", "all_proxy", "no_proxy")


class Network:
    """Scripted DNS and DoH answers; every TCP dial stays on loopback."""

    def __init__(self) -> None:
        self.system = {
            "origin.example": ["1.1.1.1"],
            "fake.example": ["198.18.0.7"],
            "hop.example": ["198.18.0.8"],
            "leak.example": ["198.18.0.9"],
            "bad-doh.example": ["198.18.0.10"],
        }
        self.doh = {
            "fake.example": ["8.8.8.8"],
            "hop.example": ["1.1.1.1"],
            "leak.example": ["10.0.0.5"],
            "bad-doh.example": ["198.18.0.10"],
        }
        self.doh_queries: list[str] = []
        self.connects: list[str] = []
        self.snis: list[str] = []
        self.paths: list[str] = []
        self.handlers: set[asyncio.Task[None]] = set()

    async def resolve(self, host: str, port: int) -> list[str]:
        if host not in self.system:
            raise socket.gaierror(socket.EAI_NONAME, "unknown")
        return self.system[host]

    def doh_reply(self, request: httpx.Request) -> httpx.Response:
        query = request.content
        offset, labels = 12, []
        while length := query[offset]:
            labels.append(query[offset + 1 : offset + 1 + length].decode())
            offset += 1 + length
        record = struct.unpack_from(">H", query, offset + 1)[0]
        host = ".".join(labels)
        self.doh_queries.append(f"{host}/{'A' if record == 1 else 'AAAA'}")
        answers = [
            socket.inet_aton(value)
            for value in self.doh.get(host, [])
            if record == 1 and ":" not in value
        ]
        # A CNAME first, then the addresses with a compression pointer to the question.
        cname = b"\xc0\x0c" + struct.pack(">HHIH", 5, 1, 60, 2) + b"\xc0\x0c"
        body = (
            query[:2]
            + struct.pack(">HHHHH", 0x8180, 1, len(answers) + 1, 0, 0)
            + query[12 : offset + 5]
            + cname
            + b"".join(b"\xc0\x0c" + struct.pack(">HHIH", 1, 1, 60, 4) + value for value in answers)
        )
        return httpx.Response(
            200, content=body, headers={"content-type": "application/dns-message"}
        )

    async def origin(self, reader, writer) -> None:
        self.handlers.add(asyncio.current_task())
        try:
            raw = await reader.readuntil(b"\r\n\r\n")
            path = raw.decode("latin1").split(" ")[1]
            self.paths.append(path)
            if path == "/redirect":
                writer.write(
                    b"HTTP/1.1 302 Found\r\nLocation: https://hop.example/final\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
            elif path == "/leak":
                writer.write(
                    b"HTTP/1.1 302 Found\r\nLocation: https://leak.example/inside\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
            elif path == "/forbidden":
                body = b"secret refusal body"
                writer.write(
                    b"HTTP/1.1 403 Forbidden\r\nContent-Type: text/html\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                    + body
                )
            elif path == "/slow":
                await asyncio.sleep(1.5)  # past the reader's 0.5 s timeout
                return
            else:
                kind, body = {
                    "/paper.pdf": ("application/pdf", b"%PDF-1.7 synthetic"),
                    "/script-only": ("text/html", b"<html><script>render()</script></html>"),
                }.get(
                    path,
                    (
                        "text/html",
                        b"<html><head><title> Real  Title </title></head>"
                        b"<body>Original article</body></html>",
                    ),
                )
                writer.write(
                    f"HTTP/1.1 200 OK\r\nContent-Type: {kind}\r\n"
                    f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                    + body
                )
            await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError, ssl.SSLError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError, ssl.SSLError, TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), 0.25)

    async def proxy(self, reader, writer) -> None:
        self.handlers.add(asyncio.current_task())
        upstream = None
        try:
            line = (await reader.readuntil(b"\r\n\r\n")).decode("latin1").split("\r\n")[0]
            target = line.split(" ")[1]
            assert target.split(":")[0] in PUBLIC, target
            self.connects.append(target)
            upstream_reader, upstream = await asyncio.open_connection("127.0.0.1", self.tls_port)
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()

            async def pump(source, destination):
                with contextlib.suppress(ConnectionError):
                    while chunk := await source.read(65536):
                        destination.write(chunk)
                        await destination.drain()
                destination.close()  # one side gone ends the tunnel

            await asyncio.gather(pump(reader, upstream), pump(upstream_reader, writer))
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            for stream in (writer, upstream):
                if stream is not None:
                    stream.close()


@pytest_asyncio.fixture
async def network(monkeypatch, tmp_path) -> AsyncIterator[Network]:
    net = Network()
    for key in _PROXY_ENV:
        monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv(key.upper(), raising=False)
    ca = trustme.CA()
    cert = ca.issue_cert(*HOSTS)
    ca_path = tmp_path / "ca.pem"
    ca.cert_pem.write_to_path(ca_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_path))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    cert.configure_cert(context)
    context.set_servername_callback(lambda _, name, __: net.snis.append(name))
    tls = await asyncio.start_server(net.origin, "127.0.0.1", 0, ssl=context)
    proxy = await asyncio.start_server(net.proxy, "127.0.0.1", 0)
    net.tls_port = tls.sockets[0].getsockname()[1]
    monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{proxy.sockets[0].getsockname()[1]}")
    monkeypatch.setattr(media_resolver, "_resolve_host", net.resolve)
    connect_tcp = anyio.connect_tcp

    async def loopback_only(remote_host, remote_port, **kwargs):
        assert str(remote_host) == "127.0.0.1", "Test attempted non-loopback network"
        return await connect_tcp(remote_host, remote_port, **kwargs)

    monkeypatch.setattr(anyio, "connect_tcp", loopback_only)
    original_init = doh_module.DohResolver.__init__

    def doh_endpoint(self, url, *, timeout_seconds):
        original_init(self, url, timeout_seconds=timeout_seconds)
        # The real wire format and client, only the endpoint's socket is scripted.
        self._client = httpx.AsyncClient(transport=httpx.MockTransport(net.doh_reply))

    monkeypatch.setattr(doh_module.DohResolver, "__init__", doh_endpoint)
    try:
        yield net
    finally:
        for server in (proxy, tls):
            server.close()
        await asyncio.wait_for(asyncio.gather(*net.handlers, return_exceptions=True), 5)


def write_artifact(path: Path, payload: dict[str, Any]) -> None:
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"source_revision": revision, **payload}, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8",
    )


CASES = [
    # (case, url, doh configured)
    ("public_html", "https://origin.example/article", False),
    ("fake_ip_without_doh", "https://fake.example/article", False),
    ("fake_ip_with_doh", "https://fake.example/article", True),
    ("redirect_via_fake_ip_hops", "https://fake.example/redirect", True),
    ("redirect_to_private_doh_answer", "https://fake.example/leak", True),
    ("doh_returns_virtual_address", "https://bad-doh.example/article", True),
    ("dns_failure", "https://missing.example/article", False),
    ("http_refusal", "https://origin.example/forbidden", False),
    ("unsupported_document", "https://origin.example/paper.pdf", False),
    ("empty_body", "https://origin.example/script-only", False),
    ("timeout", "https://origin.example/slow", False),
]


async def read(net: Network, tmp_path: Path, case: str, url: str, doh: bool) -> dict[str, Any]:
    connects, queries = len(net.connects), len(net.doh_queries)
    reader = DirectPageExtractor(
        state=BridgeState(tmp_path / f"{case}.sqlite3"),
        timeout_seconds=0.5 if case == "timeout" else 5,
        doh_url=DOH_URL if doh else "",
    )
    outcome: dict[str, Any] = {"case": case, "doh": doh}
    try:
        source = await reader.extract(url, "what does it say")
        outcome.update(error=None, text=source.relevant_content, title=source.title)
    except WebSearchError as exc:
        outcome.update(error=exc.code, detail=exc.detail, text=None)
    finally:
        await reader.close()
    outcome.update(transport=net.connects[connects:], doh_queries=net.doh_queries[queries:])
    return outcome


async def test_fake_ip_pages_resolve_through_doh_and_failures_name_their_stage(network, tmp_path):
    results = []
    try:
        for case, url, doh in CASES:
            results.append(await read(network, tmp_path, case, url, doh))
    finally:
        write_artifact(ARTIFACT, {"issue": 875, "cases": results})
    by = {item["case"]: item for item in results}
    # R6: ordinary public answers are used directly, DoH untouched.
    assert by["public_html"]["text"] == "Real Title\nOriginal article"
    assert by["public_html"]["title"] == "Real Title" and by["public_html"]["doh_queries"] == []
    # R1: without DoH the virtual address is named, no HTTP is attempted.
    assert by["fake_ip_without_doh"]["error"] == "proxy_virtual_address"
    assert by["fake_ip_without_doh"]["transport"] == []
    # R1/R2: with DoH the real public answer is validated and pinned.
    assert by["fake_ip_with_doh"]["text"] and by["fake_ip_with_doh"]["transport"] == ["8.8.8.8:443"]
    # R3: each hop is resolved and validated again.
    redirect = by["redirect_via_fake_ip_hops"]
    assert redirect["text"] and redirect["transport"] == ["8.8.8.8:443", "1.1.1.1:443"]
    assert {query.split("/")[0] for query in redirect["doh_queries"]} == {
        "fake.example",
        "hop.example",
    }
    leak = by["redirect_to_private_doh_answer"]
    assert leak["error"] == "private_url" and leak["transport"] == ["8.8.8.8:443"]
    # R2: a virtual answer from DoH is still not public.
    assert by["doh_returns_virtual_address"]["error"] == "private_url"
    assert by["doh_returns_virtual_address"]["transport"] == []
    # R4: one code per stage.
    assert by["dns_failure"]["error"] == "dns_failed" and by["dns_failure"]["transport"] == []
    assert by["http_refusal"]["error"] == "http_error" and "403" in by["http_refusal"]["detail"]
    assert by["unsupported_document"]["error"] == "unsupported_page"
    assert "application/pdf" in by["unsupported_document"]["detail"]
    assert by["empty_body"]["error"] == "empty_page"
    assert by["timeout"]["error"] == "timeout"
    # R5: no URL, body or proxy setting in any error text.
    for item in results:
        detail = item.get("detail") or ""
        assert "example" not in detail and "secret" not in detail and "127.0.0.1" not in detail


LIVE_SAMPLE = (
    "https://example.com/",
    "https://www.python.org/",
    "https://www.wikipedia.org/",
    "https://www.rfc-editor.org/rfc/rfc8484.html",
    "https://www.iana.org/help/example-domains",
    "https://www.gnu.org/",
    "https://www.w3.org/",
    "https://www.debian.org/",
    "https://www.mozilla.org/en-US/",
    "https://github.com/",
)


@pytest.mark.skipif(
    os.environ.get("YUKI_LIVE_WEB_PROBE") != "1",
    reason="opt-in live public-page probe on this machine's real resolver",
)
async def test_live_public_pages(tmp_path):
    """The same public sample with and without WEB_DOH_URL (YUKI_LIVE_DOH_URL)."""
    doh_url = os.environ.get("YUKI_LIVE_DOH_URL", "https://223.5.5.5/dns-query")
    results = []
    for doh in ("", doh_url):
        for url in LIVE_SAMPLE:
            reader = DirectPageExtractor(
                state=BridgeState(tmp_path / f"live-{bool(doh)}.sqlite3"),
                timeout_seconds=20,
                doh_url=doh,
            )
            try:
                source = await reader.extract(url, "probe")
                results.append(
                    {
                        "url": url,
                        "doh": bool(doh),
                        "error": None,
                        "text_chars": len(source.relevant_content),
                    }
                )
            except WebSearchError as exc:
                results.append({"url": url, "doh": bool(doh), "error": exc.code})
            finally:
                await reader.close()
    write_artifact(LIVE_ARTIFACT, {"doh_url": doh_url, "results": results})
