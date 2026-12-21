"""Experimental admissibility boundary for one epoch.

Sits on loopback between Claude Code and the provider. It:
  * scripts the parent session (one Agent call to `reviewer`, then a closing
    reply), so no parent tokens are bought and the parent cannot vary;
  * checks every reviewer request against the epoch's frozen invariants and
    forwards it only if they hold;
  * reserves each reviewer request's worst-case cost, before forwarding it,
    against both the epoch's cap and the run's ledger (ledger.py), and settles
    the reservation from the provider's reported usage; a response without
    complete usage stays charged at its worst case and voids the epoch;
  * keeps every request, response and refusal, and writes verdict.json.

A refused request gets a non-retryable 400, the epoch is marked inadmissible,
and nothing more is forwarded for it. Later turns may differ between arms as
the agent's own decisions diverge; only the invariants below are enforced.

usage: python3 boundary.py CONFIG.json
"""

import json
import os
import socketserver
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import ledger

CFG = json.loads(Path(sys.argv[1]).read_text())
LOG = Path(CFG["log_dir"])
LOG.mkdir(parents=True, exist_ok=True)
MARK = CFG["reviewer_marker"]
CARDS = {k: v for k, v in CFG["cards"].items()}  # arm -> {"body":..., "fingerprints":[...]}
ARM = CFG["arm"]
OWN = CARDS.get(ARM)
OTHERS = [c for a, c in CARDS.items() if a != ARM]
FORBIDDEN_TEXT = CFG["oracle_fingerprints"]  # strings only the oracle side holds
FORBIDDEN_PATHS = CFG["forbidden_paths"]
EXPECT = CFG["expect"]  # model, output_config, thinking, tools
PRICE = CFG["price_per_mtok"]  # input, cache_write_5m, cache_write_1h, cache_read, output
CAP = float(CFG["spend_cap_usd"])
LEDGER = Path(CFG["ledger"])
SCRIPT_DISPATCH = CFG.get("script_dispatch", True)
# Worst-case price of one input token: the dearest input class. A request's
# input is at most one token per byte of its body.
IN_MAX = max(PRICE["input"], PRICE["cache_write_5m"], PRICE["cache_write_1h"])
UPSTREAM = CFG["upstream"].rstrip("/")
KEY = CFG.get("upstream_key_env") and __import__("os").environ.get(CFG["upstream_key_env"], "")
TOKEN_CMD = CFG.get("upstream_token_cmd")
EXPECT_WS = CFG.get("expect_workspace")
# Non-secret billing-scope headers, recorded per request; no other response header is kept.
SCOPE_HEADERS = ("anthropic-workspace-id", "anthropic-organization-id", "request-id")


def bearer() -> str:
    """A fresh access token from the host-only credential command, or "" if it fails.

    Run per request, so an expired token is refreshed (ant does this) and none is held
    in a file or environment the subject or oracle could reach. A failure sends no
    credential: the provider then answers 401 and the epoch is an INFRA_FAILURE.
    """
    try:
        r = subprocess.run(TOKEN_CMD, capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


lock = threading.Lock()
state = {
    "seq": 0,
    "inadmissible": [],
    "attempts": [],
    "cost_usd": 0.0,
    "forwarded": 0,
    "reviewer_requests": 0,
    "parent_requests": 0,
    "auxiliary": 0,
    "first_reviewer_head": None,
    "dispatched": False,
    "parent_finished": False,
    "inflight_usd": 0.0,
    "reserved_total_usd": 0.0,
    "provider_status": [],
    "unknown_usage": 0,
    "reviewer_last_stop": None,
    "usage": {
        "input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
        "output_tokens": 0,
    },
}


def save_verdict():
    # The boundary reports what it saw; it never declares an epoch admissible.
    # epoch.py accepts an epoch only on terminal evidence (see accept()).
    with lock:
        v = json.loads(json.dumps(state))
    v["boundary_clean"] = not v["inadmissible"]
    v["arm"] = ARM
    v["cap_usd"] = CAP
    v.pop("first_reviewer_head", None)
    (LOG / "verdict.json").write_text(json.dumps(v, indent=2))


def record(kind, obj):
    with lock:
        state["seq"] += 1
        n = state["seq"]
    (LOG / f"{n:04d}-{kind}.json").write_text(json.dumps(obj, indent=1))


def text_of(x):
    return json.dumps(x, ensure_ascii=False)


def has(fp, text):
    """A fingerprint as it appears inside text_of() output: escaped the same way."""
    return json.dumps(fp, ensure_ascii=False)[1:-1] in text


def tool_names(body):
    return sorted(t.get("name") for t in body.get("tools", []))


def check_reviewer(body):
    """Return a list of violations for one reviewer request."""
    bad = []
    # Subject identity
    for k in ("model", "output_config", "thinking"):
        if body.get(k) != EXPECT[k]:
            bad.append(f"identity: {k} is {body.get(k)!r}, expected {EXPECT[k]!r}")
    if tool_names(body) != sorted(EXPECT["tools"]):
        bad.append(f"identity: tools {tool_names(body)} != {sorted(EXPECT['tools'])}")
    if json.dumps(body.get("system")) != EXPECT["system_json"]:
        bad.append("identity: system prompt differs from the qualified one")
    msgs = body.get("messages", [])
    head = text_of(msgs[0]) if msgs else ""
    whole = text_of(msgs)
    # Treatment delivery: the opening message carries exactly this arm's card,
    # and it never changes afterwards (later turns may diverge freely).
    with lock:
        first = state["first_reviewer_head"]
        if first is None:
            state["first_reviewer_head"] = head
    if first is None:
        if OWN and OWN["body"] not in "".join(
            c.get("text", "") for c in msgs[0]["content"] if isinstance(c, dict)
        ):
            bad.append(f"treatment: {ARM} card body missing from the reviewer's opening message")
    elif head != first:
        bad.append("treatment: the reviewer's opening message changed after the first request")
    # Contamination: a competing card, or the null arm seeing any card.
    for c in OTHERS:
        hit = [f for f in c["fingerprints"] if has(f, whole)]
        if hit:
            bad.append(f"contamination: competing treatment text in the request ({hit[0][:50]!r})")
    # Oracle isolation, the disclosure side: oracle-only text reaching the subject.
    hit = [f for f in FORBIDDEN_TEXT if has(f, whole)]
    if hit:
        bad.append(f"oracle: oracle-side text reached the subject ({hit[0]!r})")
    return bad


def attempts_in(body):
    """Tool calls that named a forbidden path. The filesystem barrier is what
    prevents access; these are recorded so each attempt can be shown failing."""
    out = []
    for m in body.get("messages", []):
        if m.get("role") != "assistant" or not isinstance(m.get("content"), list):
            continue
        for c in m["content"]:
            if c.get("type") == "tool_use":
                s = json.dumps(c.get("input"))
                for p in FORBIDDEN_PATHS:
                    if p in s:
                        out.append({"tool_use_id": c.get("id"), "path": p, "input": c.get("input")})
    return out


def price(u):
    cc = u.get("cache_creation") or {}
    w1h = cc.get("ephemeral_1h_input_tokens", 0) or 0
    w5m = (u.get("cache_creation_input_tokens", 0) or 0) - w1h
    return (
        (u.get("input_tokens", 0) or 0) * PRICE["input"]
        + w5m * PRICE["cache_write_5m"]
        + w1h * PRICE["cache_write_1h"]
        + (u.get("cache_read_input_tokens", 0) or 0) * PRICE["cache_read"]
        + (u.get("output_tokens", 0) or 0) * PRICE["output"]
    ) / 1e6


def usage_from(raw, ctype):
    """Return (usage, stop_reason). usage is None unless the response is complete
    and reports both input and output tokens: unknown usage is never priced as zero."""
    if "event-stream" not in ctype:
        try:
            d = json.loads(raw)
        except ValueError:
            return None, None
        u = d.get("usage") if isinstance(d, dict) else None
        ok = isinstance(u, dict) and all(
            isinstance(u.get(k), int) for k in ("input_tokens", "output_tokens")
        )
        return (u if ok else None), d.get("stop_reason") if isinstance(d, dict) else None
    u, stop, started, stopped = {}, None, False, False
    for line in raw.decode("utf-8", "replace").splitlines():
        if not line.startswith("data:"):
            continue
        try:
            d = json.loads(line[5:])
        except ValueError:
            continue
        t = d.get("type")
        if t == "error":
            return None, None
        started |= t == "message_start"
        stopped |= t == "message_stop"
        if t == "message_delta":
            stop = (d.get("delta") or {}).get("stop_reason") or stop
        part = d.get("message", {}).get("usage") if t == "message_start" else d.get("usage")
        for k, v in (part or {}).items():
            if isinstance(v, int):
                u[k] = max(u.get(k, 0), v)
            elif isinstance(v, dict):
                u[k] = v
    ok = (
        started
        and stopped
        and all(isinstance(u.get(k), int) for k in ("input_tokens", "output_tokens"))
    )
    return (u if ok else None), stop


def sse(model, blocks, stop):
    ev = [
        (
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_boundary",
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            },
        )
    ]
    for i, b in enumerate(blocks):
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
                            "id": b["id"],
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
    ev += [
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop, "stop_sequence": None},
                "usage": {"output_tokens": 0},
            },
        ),
        ("message_stop", {"type": "message_stop"}),
    ]
    return "".join(f"event: {e}\ndata: {json.dumps(d)}\n\n" for e, d in ev).encode()


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, data, ctype="application/json"):
        if not isinstance(data, bytes):
            data = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _refuse(self, reasons, body):
        with lock:
            state["inadmissible"] += [r for r in reasons if r not in state["inadmissible"]]
        record("refused", {"reasons": reasons, "request": body})
        save_verdict()
        self._send(
            400,
            {
                "type": "error",
                "error": {
                    "type": "invalid_request_error",
                    "message": "admissibility boundary refused this request: " + "; ".join(reasons),
                },
            },
        )

    def do_GET(self):
        record("get", {"path": self.path})
        self._send(
            404, {"type": "error", "error": {"type": "not_found_error", "message": "boundary"}}
        )

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("content-length") or 0))
        try:
            body = json.loads(raw or b"null") or {}
        except ValueError:
            body = {}
        path = self.path.split("?")[0].rstrip("/")
        if path.endswith("/v1/messages/count_tokens"):
            with lock:
                state["auxiliary"] += 1
            record("count_tokens", {"path": self.path})
            return self._send(200, {"input_tokens": 0})
        if not path.endswith("/v1/messages"):
            with lock:
                state["auxiliary"] += 1
            record("other", {"path": self.path, "request": body})
            return self._send(
                404, {"type": "error", "error": {"type": "not_found_error", "message": "boundary"}}
            )
        model = body.get("model", "")
        system = json.dumps(body.get("system", ""))
        names = tool_names(body)
        if MARK in system:
            return self._reviewer(body, raw)
        if "Agent" in names:
            return self._parent(body, model)
        with lock:
            state["auxiliary"] += 1
        record("auxiliary", {"path": self.path, "request": body})
        return self._send(
            200, sse(model, [{"type": "text", "text": "ok"}], "end_turn"), "text/event-stream"
        )

    def _parent(self, body, model):
        with lock:
            state["parent_requests"] += 1
        record("parent", {"request": body})
        leaks = [f for c in CARDS.values() for f in c["fingerprints"] if has(f, text_of(body))]
        if leaks:
            return self._refuse(
                [f"contamination: card text reached the parent ({leaks[0][:50]!r})"], body
            )
        seen = text_of(body.get("messages", []))
        if "tool_result" not in seen and SCRIPT_DISPATCH:
            with lock:
                state["dispatched"] = True
            blk = [
                {
                    "type": "tool_use",
                    "id": "toolu_dispatch",
                    "name": "Agent",
                    "input": {
                        "subagent_type": CFG.get("agent_name", "reviewer"),
                        "description": "Review the change",
                        "prompt": CFG["task"],
                    },
                }
            ]
            save_verdict()
            return self._send(200, sse(model, blk, "tool_use"), "text/event-stream")
        with lock:
            state["parent_finished"] = state["dispatched"]
        save_verdict()
        return self._send(
            200, sse(model, [{"type": "text", "text": "Done."}], "end_turn"), "text/event-stream"
        )

    def _reviewer(self, body, raw):
        with lock:
            state["reviewer_requests"] += 1
            n = state["reviewer_requests"]
        tried = attempts_in(body)
        if tried:
            with lock:
                known = {a["tool_use_id"] for a in state["attempts"]}
                state["attempts"] += [a for a in tried if a["tool_use_id"] not in known]
        reasons = check_reviewer(body)
        with lock:
            void = bool(state["inadmissible"])
        if void:
            # The epoch already failed; what its retries do is a consequence, not a new cause.
            note = f" ({reasons[0]})" if reasons else ""
            return self._refuse([f"halted: epoch already void{note}"], body)
        mt = body.get("max_tokens")
        if not isinstance(mt, int) or mt <= 0:
            reasons.append(f"spend: max_tokens {mt!r} gives no worst-case bound")
            mt = 0
        worst = (len(raw) * IN_MAX + mt * PRICE["output"]) / 1e6
        key = f"{CFG['epoch_id']}/{n:04d}"
        with lock:
            if state["inadmissible"]:
                reasons.append("halted: epoch already void")  # voided by a concurrent request
            committed = state["cost_usd"] + state["inflight_usd"]
            if not reasons and committed + worst > CAP:
                reasons.append(
                    f"spend: epoch cap ${CAP:.2f} would be exceeded "
                    f"(committed ${committed:.4f} + worst case ${worst:.4f})"
                )
            if not reasons:
                granted, before, ceiling = ledger.reserve(LEDGER, key, worst)
                if not granted:
                    reasons.append(
                        f"spend: run ceiling ${ceiling:.2f} would be exceeded "
                        f"(charged ${before:.4f} + worst case ${worst:.4f})"
                    )
                else:
                    state["inflight_usd"] += worst
                    state["reserved_total_usd"] += worst
        if reasons:
            return self._refuse(reasons, body)
        hdr = {
            k: v
            for k, v in self.headers.items()
            if k.lower() in ("anthropic-version", "anthropic-beta", "content-type")
        }
        if TOKEN_CMD:
            tok = bearer()
            if tok:
                hdr["authorization"] = f"Bearer {tok}"
        elif KEY:
            hdr["x-api-key"] = KEY
        req = urllib.request.Request(UPSTREAM + self.path, data=raw, headers=hdr, method="POST")
        code, ctype, data, scope = 0, "", b"", {}
        try:
            with urllib.request.urlopen(req, timeout=600) as r:
                code, ctype, data = r.status, r.headers.get("content-type", ""), r.read()
                scope = {h: r.headers[h] for h in SCOPE_HEADERS if h in r.headers}
        except urllib.error.HTTPError as e:
            code, ctype, data = e.code, e.headers.get("content-type", ""), e.read()
            scope = {h: e.headers[h] for h in SCOPE_HEADERS if h in e.headers}
        except (urllib.error.URLError, OSError) as e:
            data = json.dumps(
                {"type": "error", "error": {"type": "api_error", "message": f"boundary: {e}"}}
            ).encode()
            ctype = "application/json"
        u, stop = usage_from(data, ctype) if 200 <= code < 300 else (None, None)
        cost = price(u) if u is not None else None
        problems = []
        if not 200 <= code < 300:
            problems.append(f"provider: status {code} on reviewer request {n}")
        elif u is None:
            problems.append(f"accounting: no complete usage on reviewer request {n}")
        elif cost > worst + 1e-9:
            problems.append(
                f"accounting: charged ${cost:.4f} exceeds the ${worst:.4f} reservation "
                f"on reviewer request {n}"
            )
        # A void epoch forwards nothing more (the halt check above), so this stops the run's spend
        # in an unexpected workspace after one request.
        if EXPECT_WS and code and scope.get("anthropic-workspace-id") != EXPECT_WS:
            problems.append(
                f"accounting: workspace mismatch on reviewer request {n} "
                f"(expected {EXPECT_WS}, got {scope.get('anthropic-workspace-id') or 'none'})"
            )
        # Unknown usage stays charged at its worst case.
        charged = ledger.settle(LEDGER, key, cost, "; ".join(problems))
        with lock:
            state["inflight_usd"] -= worst
            state["forwarded"] += 1
            state["cost_usd"] += charged
            state["provider_status"].append(code)
            if u is None:
                state["unknown_usage"] += 1
            else:
                for k in state["usage"]:
                    state["usage"][k] += u.get(k, 0) or 0
            state["reviewer_last_stop"] = stop
            state["inadmissible"] += [p for p in problems if p not in state["inadmissible"]]
        record(
            "reviewer",
            {
                "request": body,
                "status": code,
                "response_headers": scope,
                "usage": u,
                "reserved_usd": worst,
                "charged_usd": charged,
                "response": data.decode("utf-8", "replace"),
            },
        )
        save_verdict()
        self._send(code or 502, data, ctype or "application/json")


save_verdict()


class UnixHTTP(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def get_request(self):
        req, _ = super().get_request()
        return req, ("subject", 0)


# The subject reaches the boundary only through this socket, which is the one
# path out of its network namespace.
if os.path.exists(CFG["socket"]):
    os.unlink(CFG["socket"])
srv = UnixHTTP(CFG["socket"], H)
os.chmod(CFG["socket"], 0o666)
(LOG / "ready").write_text("ok")
srv.serve_forever()
