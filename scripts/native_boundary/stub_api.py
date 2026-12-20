"""Zero-spend request-boundary capture for Claude Code.

Listens on 127.0.0.1, records every request (path, safe headers, JSON body)
to a JSONL file, and answers with a canned end_turn reply. It never forwards
anything, so no tokens are bought. Point the CLI at it with
ANTHROPIC_BASE_URL=http://127.0.0.1:PORT and a dummy ANTHROPIC_API_KEY.

usage: python3 stub_api.py PORT OUT.jsonl
"""

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT, OUT = int(sys.argv[1]), sys.argv[2]
# MODE=dispatch: a request that offers the Agent tool and has no tool_result yet
# is answered with one Agent call to subagent "reviewer" carrying TASK; every
# other request gets the canned end_turn reply.
MODE = sys.argv[3] if len(sys.argv) > 3 else "reply"
TASK = sys.argv[4] if len(sys.argv) > 4 else ""
REPLY = "No changes."
SAFE = {"anthropic-version", "anthropic-beta", "user-agent", "content-type", "x-app"}


def wants_dispatch(body):
    if MODE != "dispatch" or not body:
        return False
    names = {t.get("name") for t in body.get("tools", [])}
    seen = json.dumps(body.get("messages", []))
    return "Agent" in names and "tool_result" not in seen


def sse_tool(model):
    inp = json.dumps(
        {"subagent_type": "reviewer", "description": "Review the change", "prompt": TASK}
    )
    ev = [
        (
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_stub",
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                },
            },
        ),
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {
                    "type": "tool_use",
                    "id": "toolu_stub1",
                    "name": "Agent",
                    "input": {},
                },
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "input_json_delta", "partial_json": inp},
            },
        ),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                "usage": {"output_tokens": 2},
            },
        ),
        ("message_stop", {"type": "message_stop"}),
    ]
    return "".join(f"event: {e}\ndata: {json.dumps(d)}\n\n" for e, d in ev).encode()


def sse(model):
    ev = [
        (
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_stub",
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                },
            },
        ),
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": REPLY},
            },
        ),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 2},
            },
        ),
        ("message_stop", {"type": "message_stop"}),
    ]
    return "".join(f"event: {e}\ndata: {json.dumps(d)}\n\n" for e, d in ev).encode()


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _record(self, body):
        with open(OUT, "a") as f:
            f.write(
                json.dumps(
                    {
                        "method": self.command,
                        "path": self.path,
                        "headers": {
                            k.lower(): v for k, v in self.headers.items() if k.lower() in SAFE
                        },
                        "body": body,
                    }
                )
                + "\n"
            )

    def _send(self, code, payload, ctype="application/json"):
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._record(None)
        self._send(404, {"type": "error", "error": {"type": "not_found_error", "message": "stub"}})

    def do_POST(self):
        n = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            body = json.loads(raw or b"null")
        except ValueError:
            body = {"_unparsed": raw[:2000].decode("utf-8", "replace")}
        self._record(body)
        path = self.path.split("?")[0].rstrip("/")
        if path.endswith("/v1/messages/count_tokens"):
            return self._send(200, {"input_tokens": 1})
        if path.endswith("/v1/messages"):
            model = (body or {}).get("model", "stub")
            if (body or {}).get("stream") and wants_dispatch(body):
                return self._send(200, sse_tool(model), "text/event-stream")
            if (body or {}).get("stream"):
                return self._send(200, sse(model), "text/event-stream")
            return self._send(
                200,
                {
                    "id": "msg_stub",
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [{"type": "text", "text": REPLY}],
                    "stop_reason": "end_turn",
                    "stop_sequence": None,
                    "usage": {"input_tokens": 1, "output_tokens": 2},
                },
            )
        return self._send(
            404, {"type": "error", "error": {"type": "not_found_error", "message": "stub"}}
        )


ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
