"""A local stand-in for an OpenAI-compatible Chat Completions service."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

KEY = "sk-test-secret-0123456789"


def message(content: str = "", tool_calls: list[dict[str, Any]] | None = None,
            prompt: int = 100, cached: int = 20, completion: int = 10) -> dict[str, Any]:
    msg: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return {"choices": [{"message": msg}],
            "usage": {"prompt_tokens": prompt, "completion_tokens": completion,
                      "prompt_tokens_details": {"cached_tokens": cached}}}


def call(name: str, args: dict[str, Any], cid: str = "c1") -> dict[str, Any]:
    return {"id": cid, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


class FakeOpenAI:
    """Answers each request with the next scripted reply: a response body, or
    ``(status, body)``. Requests (headers and JSON bodies) are kept in ``requests``."""

    def __init__(self, replies: list[Any]) -> None:
        self.replies = list(replies)
        self.requests: list[dict[str, Any]] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.requests.append({"path": self.path, "headers": dict(self.headers),
                                      "body": body})
                reply = fake.replies.pop(0) if fake.replies else (500, {"error": "no script"})
                status, data = reply if isinstance(reply, tuple) else (200, reply)
                raw = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *_args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    @contextmanager
    def running(self) -> Iterator[FakeOpenAI]:
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        try:
            yield self
        finally:
            self.server.shutdown()
            self.server.server_close()


def write_config(path: Path, url: str, *, extra: str = "") -> Path:
    path.write_text(f"""\
default = "main"

[exchange_rates]
CNY = 0.5

[profiles.main]
base_url = "{url}"
model = "fake-model"
key_env = "FAKE_API_KEY"
price = {{ input = 2.0, cached_input = 1.0, output = 4.0, currency = "CNY" }}
{extra}
""")
    return path


def secret_free(root: Path) -> list[Path]:
    """Files under ``root`` that contain the test key."""
    return [p for p in root.rglob("*") if p.is_file() and KEY.encode() in p.read_bytes()]


def response(rid: str, text: str = "", calls: Sequence[tuple[str, str, dict[str, Any]]] = (),
             prompt: int = 100, cached: int = 20, completion: int = 10) -> dict[str, Any]:
    """A Responses API reply; ``calls`` are ``(call_id, name, arguments)``."""
    output: list[dict[str, Any]] = [{"type": "reasoning", "id": f"rs_{rid}", "summary": []}]
    if text:
        output.append({"type": "message", "role": "assistant",
                       "content": [{"type": "output_text", "text": text}]})
    output += [{"type": "function_call", "call_id": cid, "name": name,
                "arguments": json.dumps(args)} for cid, name, args in calls]
    return {"id": rid, "status": "completed", "output": output,
            "usage": {"input_tokens": prompt, "output_tokens": completion,
                      "input_tokens_details": {"cached_tokens": cached}}}
