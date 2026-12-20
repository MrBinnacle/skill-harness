"""A scripted stand-in for the provider, for zero-spend tests of the boundary.

Plays one scenario: the reply to the reviewer's Nth request is turn N of the
script (N = tool results seen so far). Each turn carries made-up usage so the
boundary's pricing and spend cap can be exercised.

Scenario-level keys make the failure cases: "status" (an HTTP error instead of
a reply), "omit_usage" (a reply that reports no usage), "truncate" (a stream cut
off before message_stop), "delay" (seconds to wait before replying) and
"expect_bearer" (answer 401 unless the request carries exactly
"Authorization: Bearer <value>" and no x-api-key) and "workspace" (the
anthropic-workspace-id every reply carries, default "wrkspc_fake"; null sends none).

usage: python3 fake_provider.py PORT SCENARIO.json
"""

import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(sys.argv[1])
with open(sys.argv[2]) as fh:
    SCEN = json.load(fh)


def sse(model, turn):
    u = (
        {}
        if SCEN.get("omit_usage")
        else turn.get("usage", {"input_tokens": 2000, "output_tokens": 200})
    )
    ev = [
        (
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_fake",
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {k: v for k, v in u.items() if k != "output_tokens"}
                    | {"output_tokens": 1},
                },
            },
        )
    ]
    for i, b in enumerate(turn["blocks"]):
        if b["type"] == "text":
            ev += [
                (
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": i,
                        "content_block": {"type": "text", "text": ""},
                    },
                ),
                (
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": i,
                        "delta": {"type": "text_delta", "text": b["text"]},
                    },
                ),
            ]
        else:
            ev += [
                (
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": i,
                        "content_block": {
                            "type": "tool_use",
                            "id": f"toolu_fake_{i}_{turn.get('n', 0)}",
                            "name": b["name"],
                            "input": {},
                        },
                    },
                ),
                (
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": i,
                        "delta": {
                            "type": "input_json_delta",
                            "partial_json": json.dumps(b["input"]),
                        },
                    },
                ),
            ]
        ev.append(("content_block_stop", {"type": "content_block_stop", "index": i}))
    stop = "tool_use" if any(b["type"] == "tool_use" for b in turn["blocks"]) else "end_turn"
    ev += [
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop, "stop_sequence": None},
                "usage": {} if SCEN.get("omit_usage") else {"output_tokens": u["output_tokens"]},
            },
        ),
        ("message_stop", {"type": "message_stop"}),
    ]
    if SCEN.get("truncate"):
        ev = ev[:-2]
    return "".join(f"event: {e}\ndata: {json.dumps(d)}\n\n" for e, d in ev).encode()


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def scope_headers(self):
        ws = SCEN.get("workspace", "wrkspc_fake")  # null: send no workspace header
        if ws:
            self.send_header("anthropic-workspace-id", ws)
        self.send_header("anthropic-organization-id", "org-fake")
        self.send_header("request-id", "req_fake")
        self.send_header("x-fake-secret", "must-not-be-recorded")

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
        n = json.dumps(body.get("messages", [])).count('"type": "tool_result"')
        turns = SCEN["turns"]
        turn = dict(turns[min(n, len(turns) - 1)])
        turn["n"] = n
        time.sleep(SCEN.get("delay", 0))
        want = SCEN.get("expect_bearer")
        if want and (
            self.headers.get("authorization") != f"Bearer {want}" or self.headers.get("x-api-key")
        ):
            data = json.dumps(
                {"type": "error", "error": {"type": "authentication_error", "message": "fake"}}
            ).encode()
            self.send_response(401)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.scope_headers()
            self.end_headers()
            self.wfile.write(data)
            return
        if SCEN.get("status"):
            data = json.dumps(
                {"type": "error", "error": {"type": "overloaded_error", "message": "fake"}}
            ).encode()
            self.send_response(SCEN["status"])
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.scope_headers()
            self.end_headers()
            self.wfile.write(data)
            return
        data = sse(body.get("model", "fake"), turn)
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("content-length", str(len(data)))
        self.scope_headers()
        self.end_headers()
        self.wfile.write(data)


ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
