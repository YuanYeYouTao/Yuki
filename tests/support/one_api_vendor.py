"""A loopback model vendor reached with one key: the only account a new install has."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Self

type Answer = tuple[int, dict[str, Any]]


def chat_answer(text: str) -> Answer:
    return 200, {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "model": "vendor-model",
        "choices": [
            {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


def refusal(status: int = 400, message: str = "image input is not supported") -> Answer:
    return status, {"error": {"message": message, "type": "invalid_request_error"}}


def has_image(body: dict[str, Any]) -> bool:
    return "data:image/" in json.dumps(body) or '"inline' in json.dumps(body)


class OneApiVendor:
    """Records every request; ``answers`` maps a path suffix to its reply.

    ``files`` are downloads by path. An answer that raises drops the connection.
    """

    def __init__(
        self,
        answers: dict[str, Callable[[dict[str, Any]], Answer]],
        files: dict[str, bytes] | None = None,
    ) -> None:
        self.requests: list[dict[str, Any]] = []
        self.files = files or {}
        vendor = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers.get("content-length", "0")))
                try:
                    body = json.loads(raw)
                except (ValueError, UnicodeDecodeError):
                    body = {"multipart": raw.decode("latin-1")}
                self._json_answer(body)

            def _json_answer(self, body: dict[str, Any]) -> None:
                vendor.requests.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "host": self.headers.get("host", "").split(":")[0],
                        "authorization": self.headers.get("authorization", "")
                        or self.headers.get("x-api-key", "")
                        or self.headers.get("x-goog-api-key", ""),
                        "body": body,
                    }
                )
                answer = next(
                    (reply for suffix, reply in answers.items() if self.path.endswith(suffix)),
                    lambda _body: refusal(404, "no such route"),
                )
                status, payload = answer(body)
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                if self.path not in vendor.files and any(self.path.endswith(k) for k in answers):
                    self._json_answer({})
                    return
                vendor.requests.append({"method": self.command, "path": self.path, "body": {}})
                data = vendor.files.get(self.path)
                self.send_response(200 if data is not None else 404)
                self.send_header("content-type", "image/png")
                self.send_header("content-length", str(len(data or b"")))
                self.end_headers()
                self.wfile.write(data or b"")

            def do_DELETE(self) -> None:
                vendor.requests.append({"method": self.command, "path": self.path, "body": {}})
                self.send_response(200)
                self.send_header("content-length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    @property
    def base_url(self) -> str:
        return f"{self.origin}/v1"

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(5)
