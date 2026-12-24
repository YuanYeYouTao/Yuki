#!/usr/bin/env python3
"""Loopback OpenAI Chat Completions stub for verify-yuki (verification scaffolding).

The model provider is Yuki's external, paid boundary. This stub speaks the same
non-streaming Chat Completions wire that ``src/yuki/llm/openai_compatible.py``
sends, so everything up to the HTTP call stays real. It scripts the Main agent
the same way ``tests/support/soul_reference_server.py`` does:

- a request that offers the ``send`` tool follows a script, one step per tool
  call already made after the latest user input: ``send`` with text
  ``verify-yuki stub reply <nonce>`` (the latest ``verify-<hex>`` in the user
  messages), then a plain final answer;
- when the line carrying that nonce also contains ``verify-work``, the script
  is ``manage_task`` start, ``send``, ``manage_task`` finish, final answer;
- any other request (self-reflection, Dream and other background purposes) gets
  ``{}`` so it cannot write invented facts.

Every request body is saved under ``--record-dir`` with a JSONL index. Request
headers are never recorded. Usage::

    stub_model.py --port 0 --port-file RUN/model-stub/port \
        --record-dir RUN/model-stub --api-key-env VERIFY_YUKI_STUB_MODEL_KEY
"""

from __future__ import annotations

import argparse
import json
import os
import re
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

NONCE = re.compile(r"verify-[0-9a-f]{8,}")


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part.get("text", "") for part in content if isinstance(part, dict))
    return ""


def _call(name: str, arguments: dict) -> dict:
    call = {
        "id": "call_" + uuid.uuid4().hex,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
    }
    return {"role": "assistant", "content": None, "tool_calls": [call]}


def decide(body: dict) -> tuple[str, dict]:
    messages = body.get("messages") or []
    tools = {
        tool.get("function", {}).get("name")
        for tool in body.get("tools") or []
        if isinstance(tool, dict)
    }
    if "send" not in tools:
        return "other", {"role": "assistant", "content": "{}"}
    user_texts = [_text(m.get("content")) for m in messages if m.get("role") == "user"]
    lines = "\n".join(user_texts).splitlines()
    nonces = NONCE.findall("\n".join(lines))
    nonce = nonces[-1] if nonces else ""
    # Only the line that carries the latest nonce asks for a Work, not older history.
    latest = [line for line in lines if nonce and nonce in line]
    wants_work = bool(latest) and "verify-work" in latest[-1]
    last_user = max(
        (index for index, m in enumerate(messages) if m.get("role") == "user"), default=-1
    )
    # Tool calls already made in this request chain, after the current user input.
    step = sum(len(m.get("tool_calls") or []) for m in messages[last_user + 1 :])
    reply = _call("send", {"text": f"verify-yuki stub reply {nonce}".strip()})
    start = {"action": "start", "goal": f"verify-yuki work {nonce}"}
    finish = {"action": "finish", "result": f"verify-yuki work done {nonce}"}
    script = (
        [
            ("start", _call("manage_task", start)),
            ("send", reply),
            ("finish", _call("manage_task", finish)),
        ]
        if wants_work
        else [("send", reply)]
    )
    if step < len(script):
        return script[step]
    return "final", {"role": "assistant", "content": "已完成。"}


class Recorder:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.lock = threading.Lock()
        self.count = 0
        (directory / "requests").mkdir(parents=True, exist_ok=True)

    def record(self, body: dict, kind: str, message: dict) -> None:
        with self.lock:
            self.count += 1
            number = self.count
            (self.directory / "requests" / f"{number:04d}.json").write_text(
                json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            index = {
                "n": number,
                "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "model": body.get("model"),
                "tools": len(body.get("tools") or []),
                "messages": len(body.get("messages") or []),
                "decision": kind,
                "response": message,
            }
            with (self.directory / "requests.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(index, ensure_ascii=False) + "\n")


def handler(recorder: Recorder, api_key: str) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def _send(self, status: int, payload: dict) -> None:
            data = json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            if self.path == "/health":
                self._send(200, {"ok": True, "requests": recorder.count})
            elif self.path == "/v1/models":
                self._send(200, {"data": [{"id": "verify-stub-model"}]})
            else:
                self._send(404, {"error": {"code": "not_found"}})

        def do_POST(self) -> None:
            if self.path != "/v1/chat/completions":
                self._send(404, {"error": {"code": "not_found"}})
                return
            if self.headers.get("Authorization") != f"Bearer {api_key}":
                self._send(401, {"error": {"code": "invalid_api_key"}})
                return
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            kind, message = decide(body)
            recorder.record(body, kind, message)
            self._send(
                200,
                {
                    "id": "verify-stub-" + uuid.uuid4().hex,
                    "object": "chat.completion",
                    "model": body.get("model"),
                    "choices": [
                        {
                            "index": 0,
                            "message": message,
                            "finish_reason": "tool_calls" if kind == "send" else "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                },
            )

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--port-file", type=Path, required=True)
    parser.add_argument("--record-dir", type=Path, required=True)
    parser.add_argument("--api-key-env", required=True)
    args = parser.parse_args()
    server = ThreadingHTTPServer(
        ("127.0.0.1", args.port), handler(Recorder(args.record_dir), os.environ[args.api_key_env])
    )
    pending = args.port_file.with_suffix(".pending")
    pending.write_text(str(server.server_address[1]), encoding="utf-8")
    pending.replace(args.port_file)
    server.serve_forever()


if __name__ == "__main__":
    main()
