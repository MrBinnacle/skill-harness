"""Pi epoch artifacts -> ParsedEvalLog: the Pi lane's parse layer.

This module is the Pi realization of the role ``parse_eval_log`` plays for
the Inspect lane: project one runtime's native artifacts into the
runtime-neutral :class:`ParsedSample` / :class:`ParsedEvalLog` models that
``write_paired_evidence`` consumes. Everything scientific stays downstream:
this module computes per-epoch ``exposed_skill`` and ``invoked_skill``
verdicts and everything else is measurement plumbing.

Realizations (declared in the runner block, per the registration contract):

* **Exposure** — the treatment card's description in Pi's native skill
  listing (channel c). Read the system field and system/developer messages
  of the first provider request captured by ``capture.ts``. The XML card
  must match the treatment's name, description and file location.
* **Invocation** — the #46 branch-(b) construct (a file-read of the
  treatment SKILL.md), which is the live body-load channel under Pi,
  plus explicit ``/skill:<name>`` expansion. The Claude ``Skill``-tool
  channel (v1 branch a) does not exist under Pi and is not claimed. Shell
  commands that read the file (``bash cat SKILL.md``) may go undetected;
  that undercount is the registered conservative direction.
* **Identity** — the session's model/thinking entries and per-message
  provider/model are verified against the launch identity; any post-initial
  change invalidates the epoch BEFORE ingest.

Parser identity (gate 3 of the registration): ``parser_identity()`` returns
this pipeline's version, content hash (parser + capture extension bytes)
and AST semantic digest (parser source, via the existing
``subject.implementation_identity`` machinery — no new algorithm). The
launcher refuses to spend when the live identity differs from the declared
one; the identity travels in ``config_json["runner"]["parser"]`` on every
Pi run.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from skill_harness.subject.implementation_identity import (
    IDENTITY_DIGEST_ALGO_VERSION,
    semantic_digest,
)
from skill_harness.subject.ingest import (
    ParsedEvalLog,
    ParsedSample,
    _extract_skill_description,
)
from skill_harness.subject.pi.pin import PiHarnessPin
from skill_harness.subject.pi.roster import RosterEntry, _read_frontmatter_name

__all__ = [
    "EXPOSURE_REALIZATION_VERSION",
    "EXPOSURE_SURFACE",
    "INVOCATION_CHANNELS",
    "INVOCATION_REALIZATION_VERSION",
    "PI_PARSER_VERSION",
    "CaptureIncompleteError",
    "EpochSpec",
    "MidEpochIdentityChangeError",
    "ParseReport",
    "PiParseError",
    "RosterAttestationError",
    "build_parsed_log",
    "parse_epoch",
    "parser_identity",
    "salvage_epoch",
]

PI_PARSER_VERSION: str = "0.4.0"

#: Declared exposure observation surface (construct = the registered
#: v2-description-channel; this string names the Pi realization of it).
EXPOSURE_SURFACE: str = "before_provider_request.payload:system-or-system-developer-message"
EXPOSURE_REALIZATION_VERSION: str = "v2-description-channel:pi-native-xml-2"

#: Declared invocation channels (construct = #46 branch (b) + explicit
#: command; the Claude Skill-tool channel does not exist under Pi).
INVOCATION_CHANNELS: tuple[str, ...] = (
    "read-tool:skill-md-path",
    "slash-skill-expansion",
)
INVOCATION_REALIZATION_VERSION: str = "v1-branch-b:pi-read-1"

_CAPTURE_EXTENSION = Path(__file__).with_name("capture.ts")


class PiParseError(Exception):
    """Base refusal for the Pi parse layer — apparatus errors, not evidence."""


class CaptureIncompleteError(PiParseError):
    """The capture directory is missing artifacts an epoch requires."""


class RosterAttestationError(PiParseError):
    """The runtime-reported roster differs from the launcher-built roster."""


class NullPromptContaminationError(PiParseError):
    """The first Null request contains the treatment description outside its native card."""


class MidEpochIdentityChangeError(PiParseError):
    """Model/provider/thinking identity moved after epoch initialization."""


@dataclass(frozen=True)
class EpochSpec:
    """Everything the launcher knows about one epoch before parsing it."""

    artifact_dir: Path
    condition: Literal["full", "null"]
    epoch: int
    scorer_name: str
    score_value: float  # existing oracle outcome: 1.0 pass, 0.0 fail
    skill_name: str
    skill_dir: Path
    pin: PiHarnessPin
    expected_roster: tuple[RosterEntry, ...]
    expected_provider: str
    expected_model: str
    expected_thinking_level: str


@dataclass(frozen=True)
class ParseReport:
    """The adapter-side audit trail for one parsed epoch.

    Not a scientific object: it records HOW the ParsedSample fields were
    obtained so a later reader can audit the classification without
    re-walking the raw artifacts.
    """

    session_id: str
    status: str
    exposed_skill: bool
    exposure_surface: str
    invoked_skill: bool
    invocation_channels_fired: tuple[str, ...]
    distinct_subject_models: tuple[str, ...]
    assistant_messages: int
    provider_requests: int
    roster_attested: tuple[str, ...] = field(default=())


def parser_identity() -> dict[str, str]:
    """This pipeline's identity: version + content hash + AST digest.

    ``content_hash`` covers this module's bytes AND the capture extension's
    bytes (NUL-joined, fixed order) — the capture half is TypeScript and has
    no canonicalizer, so its identity is byte-level tamper evidence only.
    ``semantic_digest`` covers this module's Python source through the
    existing ``subject.implementation_identity`` machinery (ast-shape-1):
    a comment-only edit moves the content hash but not the digest, the same
    two-layer split the oracle identity uses (#209).
    """
    parser_bytes = Path(__file__).read_bytes()
    capture_bytes = _CAPTURE_EXTENSION.read_bytes()
    content_hash = hashlib.sha256(parser_bytes + b"\0" + capture_bytes).hexdigest()
    return {
        "name": "skill_harness.subject.pi",
        "version": PI_PARSER_VERSION,
        "content_hash": content_hash,
        "semantic_digest": semantic_digest(parser_bytes.decode("utf-8")),
        "digest_algo_version": IDENTITY_DIGEST_ALGO_VERSION,
    }


# ---------------------------------------------------------------------------
# Capture/session loading
# ---------------------------------------------------------------------------


def _load_json(path: Path, *, what: str) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise CaptureIncompleteError(f"missing {what}: {path}") from exc
    except json.JSONDecodeError as exc:
        raise CaptureIncompleteError(f"malformed {what}: {path}: {exc}") from exc


def _load_session_entries(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Return (header, entries) from a native Pi session JSONL."""
    try:
        lines = path.read_text(encoding="utf-8").split("\n")
    except FileNotFoundError as exc:
        raise CaptureIncompleteError(f"missing session JSONL: {path}") from exc
    header: dict[str, Any] | None = None
    entries: list[dict[str, Any]] = []
    for lineno, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as exc:
            raise CaptureIncompleteError(
                f"malformed session JSONL {path} line {lineno}: {exc}"
            ) from exc
        if entry.get("type") == "session" and header is None:
            header = entry
        else:
            entries.append(entry)
    if header is None:
        raise CaptureIncompleteError(f"session JSONL {path} has no header entry")
    return header, entries


def _request_payloads(capture_dir: Path) -> list[dict[str, Any]]:
    requests_dir = capture_dir / "requests"
    first = requests_dir / "request-001.json"
    if not first.is_file():
        raise CaptureIncompleteError(f"missing mandatory first provider request: {first}")
    payloads: list[dict[str, Any]] = []
    for path in sorted(requests_dir.glob("request-*.json")):
        record = _load_json(path, what="provider request")
        payload = record.get("payload") if isinstance(record, dict) else None
        if not isinstance(payload, dict):
            raise CaptureIncompleteError(f"provider request {path} has no payload object")
        payloads.append(payload)
    return payloads


# ---------------------------------------------------------------------------
# Native skill listing in the first provider request (Pi 1.8.0)
# ---------------------------------------------------------------------------


_LISTING_TAG = re.compile(r"</?available_skills\b")
_LISTING_OPEN = "<available_skills>"
_LISTING_CLOSE = "</available_skills>"
_CARD_FIELDS = ("name", "description", "location")


def _text_blocks(content: object, *, system: bool) -> list[str]:
    if isinstance(content, str):
        return [content]
    blocks: list[str] = []
    if isinstance(content, list):
        for part in content:
            if (
                isinstance(part, dict)
                and part.get("type") in ("text", "input_text")
                and isinstance(text := part.get("text"), str)
            ):
                blocks.append(text)
            elif system:
                raise CaptureIncompleteError("first provider request has unreadable system text")
    if system and not blocks:
        raise CaptureIncompleteError("first provider request has unreadable system text")
    return blocks


def _request_prompt_text(payload: dict[str, Any]) -> tuple[list[str], list[str]]:
    system = _text_blocks(payload["system"], system=True) if "system" in payload else []
    user: list[str] = []
    messages = payload.get("messages", [])
    if not isinstance(messages, list):
        raise CaptureIncompleteError("first provider request has unreadable messages")
    for message in messages:
        if not isinstance(message, dict) or not isinstance(message.get("role"), str):
            raise CaptureIncompleteError("first provider request has a message without a role")
        role = message["role"]
        if role in ("system", "developer"):
            system.extend(_text_blocks(message.get("content"), system=True))
        elif role == "user":
            user.extend(_text_blocks(message.get("content"), system=False))
    if not any(text.strip() for text in system):
        raise CaptureIncompleteError("first provider request has no readable system text")
    return system, user


def _native_listing(system: list[str]) -> tuple[dict[str, tuple[str, str]], list[str]]:
    """Decode the XML listing and retain prompt text outside it."""
    cards: dict[str, tuple[str, str]] = {}
    prose: list[str] = []
    listing_found = False
    for text in system:
        tags = list(_LISTING_TAG.finditer(text))
        if not tags:
            prose.append(text)
            continue
        if listing_found or len(tags) != 2:
            raise CaptureIncompleteError("first provider request has an ambiguous skill listing")
        start, close = (tag.start() for tag in tags)
        if not text.startswith(_LISTING_OPEN, start) or not text.startswith(_LISTING_CLOSE, close):
            raise CaptureIncompleteError("first provider request has a malformed skill listing")
        end = close + len(_LISTING_CLOSE)
        prose.extend((text[:start], text[end:]))
        try:
            listing = ET.fromstring(text[start:end])  # noqa: S314 -- bounded XML, no DTD header
        except ET.ParseError as exc:
            raise CaptureIncompleteError(
                "first provider request has a malformed skill listing"
            ) from exc
        if listing.text and listing.text.strip():
            raise CaptureIncompleteError("first provider request has a malformed skill listing")
        listing_found = True
        for card in listing:
            if (
                card.tag != "skill"
                or card.attrib
                or (card.text and card.text.strip())
                or (card.tail and card.tail.strip())
                or tuple(child.tag for child in card) != _CARD_FIELDS
                or any(
                    child.attrib or len(child) or (child.tail and child.tail.strip())
                    for child in card
                )
            ):
                raise CaptureIncompleteError("first provider request has a malformed skill card")
            name, description, location = (child.text or "" for child in card)
            if not all(field.strip() for field in (name, description, location)) or name in cards:
                raise CaptureIncompleteError("first provider request has an ambiguous skill card")
            cards[name] = (description, location)
    return cards, prose


def _detect_exposure(payload: dict[str, Any], spec: EpochSpec, *, cwd: Path) -> bool:
    system, user = _request_prompt_text(payload)
    cards, prose = _native_listing(system)
    skill_md = spec.skill_dir / "SKILL.md"
    name = _read_frontmatter_name(skill_md) or skill_md.resolve().parent.name
    expected_description = _extract_skill_description(spec.skill_dir)
    if not expected_description:
        raise CaptureIncompleteError("treatment SKILL.md has no readable description")
    if name in cards:
        description, location = cards[name]
        if (
            description.strip() != expected_description.strip()
            or not Path(location).is_absolute()
            or _canonical(location, cwd=cwd) != _canonical(str(skill_md.resolve()), cwd=cwd)
        ):
            raise CaptureIncompleteError(
                f"first provider request has a skill card named {name!r} whose "
                "description or location differs from the treatment SKILL.md"
            )
    if spec.condition == "null":
        other_descriptions = [
            description for card, (description, _) in cards.items() if card != name
        ]
        if any(expected_description in text for text in (*prose, *user, *other_descriptions)):
            raise NullPromptContaminationError(
                f"first Null provider request contains {name!r}'s description outside its "
                "native skill card"
            )
    return name in cards


# ---------------------------------------------------------------------------
# Invocation: the registered Pi realization of #46 branch (b) + /skill:
# ---------------------------------------------------------------------------


def _canonical(path_text: str, *, cwd: Path) -> str:
    """Case-normalized absolute form for path comparison (Windows-safe)."""
    p = Path(path_text)
    if not p.is_absolute():
        p = cwd / p
    return os.path.normcase(str(p.resolve() if p.exists() else Path(os.path.abspath(p))))


def _skill_md_body(skill_dir: Path) -> str:
    """The post-frontmatter body of the treatment SKILL.md (for /skill:
    expansion detection: Pi inlines the body into the user message)."""
    text = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    if not text.startswith("---"):
        return ""
    parts = text.split("---", 2)
    if len(parts) < 3:
        return ""
    return parts[2].strip()


def _detect_invocation(
    *,
    session_entries: list[dict[str, Any]],
    events: list[dict[str, Any]],
    skill_md_path: Path,
    skill_body: str,
    session_cwd: Path,
) -> tuple[bool, tuple[str, ...]]:
    fired: list[str] = []

    # Channel 1: a read-tool call resolving to the treatment SKILL.md.
    target = _canonical(str(skill_md_path), cwd=session_cwd)
    for entry in session_entries:
        if entry.get("type") != "message":
            continue
        message = entry.get("message") or {}
        if message.get("role") != "assistant":
            continue
        for block in message.get("content") or ():
            if not isinstance(block, dict) or block.get("type") != "toolCall":
                continue
            if block.get("name") != "read":
                continue
            args = block.get("arguments") or {}
            path_text = args.get("path")
            if isinstance(path_text, str) and _canonical(path_text, cwd=session_cwd) == target:
                fired.append("read-tool:skill-md-path")
                break
        if fired:
            break

    # Channel 2: /skill:<name> expansion. Two observations of the same event:
    # the raw input text (pre-expansion, captured) and the expanded body in
    # the user message (persisted in the session). Either is sufficient;
    # neither can be produced by ordinary filesystem activity.
    skill_name = skill_md_path.parent.name
    for event in events:
        if event.get("name") != "input":
            continue
        text = ((event.get("data") or {}).get("text") or "").strip()
        if text.startswith(f"/skill:{skill_name}"):
            fired.append("slash-skill-expansion")
            break
    if "slash-skill-expansion" not in fired and skill_body:
        for entry in session_entries:
            if entry.get("type") != "message":
                continue
            message = entry.get("message") or {}
            if message.get("role") != "user":
                continue
            content = message.get("content")
            if isinstance(content, str) and skill_body in content:
                fired.append("slash-skill-expansion")
                break
            if isinstance(content, list):
                for part in content:
                    if (
                        isinstance(part, dict)
                        and isinstance(part.get("text"), str)
                        and skill_body in part["text"]
                    ):
                        fired.append("slash-skill-expansion")
                        break
            if "slash-skill-expansion" in fired:
                break

    return bool(fired), tuple(fired)


# ---------------------------------------------------------------------------
# Identity verification (fail closed, pre-ingest)
# ---------------------------------------------------------------------------


def _verify_identity(
    *,
    session_entries: list[dict[str, Any]],
    events: list[dict[str, Any]],
    agent_start: dict[str, Any],
    expected_provider: str,
    expected_model: str,
    expected_thinking: str,
) -> tuple[str, ...]:
    """Refuse on any post-initialization identity movement.

    Returns the distinct ``provider/model`` subjects observed on assistant
    messages (exactly one on success — the measured subject, which is what
    lands on the ParsedSample, not the configured one).
    """
    expected_subject = f"{expected_provider}/{expected_model}"

    # The agent-start capture must agree with the launch identity.
    observed = agent_start.get("model") or {}
    if observed.get("provider") != expected_provider or observed.get("id") != expected_model:
        raise MidEpochIdentityChangeError(
            f"agent-start model {observed.get('provider')}/{observed.get('id')} "
            f"!= launch identity {expected_subject}"
        )
    if agent_start.get("thinkingLevel") != expected_thinking:
        raise MidEpochIdentityChangeError(
            f"agent-start thinking level {agent_start.get('thinkingLevel')!r} "
            f"!= launch identity {expected_thinking!r}"
        )

    # Session entries: the initial model_change / thinking_level_change pair
    # is expected (Pi records the launch selection); anything after it, or
    # any value disagreeing with the launch identity, invalidates the epoch.
    model_changes = [e for e in session_entries if e.get("type") == "model_change"]
    for i, change in enumerate(model_changes):
        subject = f"{change.get('provider')}/{change.get('modelId')}"
        if subject != expected_subject:
            raise MidEpochIdentityChangeError(
                f"session model_change #{i} set {subject} != {expected_subject}"
            )
        if i > 0:
            raise MidEpochIdentityChangeError(
                f"session carries {len(model_changes)} model_change entries; "
                "a mid-epoch change is an apparatus error, not metadata"
            )
    thinking_changes = [e for e in session_entries if e.get("type") == "thinking_level_change"]
    for i, change in enumerate(thinking_changes):
        if change.get("thinkingLevel") != expected_thinking:
            raise MidEpochIdentityChangeError(
                f"session thinking_level_change #{i} set "
                f"{change.get('thinkingLevel')!r} != {expected_thinking!r}"
            )
        if i > 0:
            raise MidEpochIdentityChangeError(
                f"session carries {len(thinking_changes)} thinking_level_change "
                "entries; a mid-epoch change is an apparatus error"
            )

    # Runtime events must not report a change either (defense in depth: the
    # capture stream and the session are independent records of the same run).
    for event in events:
        if event.get("name") == "model_select":
            data = event.get("data") or {}
            subject = f"{data.get('provider')}/{data.get('model')}"
            if subject != expected_subject:
                raise MidEpochIdentityChangeError(
                    f"model_select event reported {subject} != {expected_subject}"
                )
        if event.get("name") == "thinking_level_select":
            data = event.get("data") or {}
            if data.get("level") != expected_thinking:
                raise MidEpochIdentityChangeError(
                    f"thinking_level_select event reported "
                    f"{data.get('level')!r} != {expected_thinking!r}"
                )

    # Per-message identity: exactly one distinct subject across all
    # assistant messages, equal to the launch identity.
    subjects = {
        f"{(entry.get('message') or {}).get('provider')}/"
        f"{(entry.get('message') or {}).get('model')}"
        for entry in session_entries
        if entry.get("type") == "message"
        and (entry.get("message") or {}).get("role") == "assistant"
    }
    subjects.discard("None/None")
    if subjects and subjects != {expected_subject}:
        raise MidEpochIdentityChangeError(
            f"assistant messages carry subjects {sorted(subjects)}; "
            f"expected exactly {expected_subject}"
        )
    return tuple(sorted(subjects))


# ---------------------------------------------------------------------------
# Roster attestation (runtime-reported vs launcher-built)
# ---------------------------------------------------------------------------


def _attest_roster(
    agent_start: dict[str, Any], expected: tuple[RosterEntry, ...]
) -> tuple[str, ...]:
    options = agent_start.get("systemPromptOptions")
    if not isinstance(options, dict):
        raise RosterAttestationError(
            "capture carries no systemPromptOptions; the runtime roster cannot be attested"
        )
    skills = options.get("skills")
    if not isinstance(skills, list):
        raise RosterAttestationError(
            "systemPromptOptions.skills is absent; the runtime roster cannot be attested"
        )
    reported: dict[str, str] = {}
    for skill in skills:
        if not isinstance(skill, dict) or not isinstance(skill.get("name"), str):
            raise RosterAttestationError(
                f"systemPromptOptions.skills carries an unrecognized entry: {skill!r}"
            )
        reported[skill["name"]] = str(skill.get("filePath") or "")
    expected_names = {entry.name for entry in expected}
    if set(reported) != expected_names:
        raise RosterAttestationError(
            f"runtime roster {sorted(reported)} != launcher roster {sorted(expected_names)}"
        )
    for entry in expected:
        reported_path = reported[entry.name]
        if reported_path:
            reported_dir = str(Path(reported_path).parent)
            if os.path.normcase(reported_dir) != os.path.normcase(str(entry.path)):
                raise RosterAttestationError(
                    f"roster member {entry.name!r} reported at {reported_path}, "
                    f"expected under {entry.path}"
                )
    return tuple(sorted(reported))


# ---------------------------------------------------------------------------
# The parse entry point
# ---------------------------------------------------------------------------


def _usage(assistant: list[dict[str, Any]]) -> dict[str, Any]:
    """Tokens and reported cost over an epoch's assistant messages.

    ``usd`` is None when no message reported a cost.
    """
    totals = {"input": 0, "cacheRead": 0, "cacheWrite": 0, "output": 0}
    costs: list[float] = []
    for message in assistant:
        usage = message.get("usage") or {}
        for name in totals:
            totals[name] += int(usage.get(name) or 0)
        cost = (usage.get("cost") or {}).get("total")
        if isinstance(cost, int | float):
            costs.append(float(cost))
    return {
        "input_tokens": totals["input"],
        "cache_read_input_tokens": totals["cacheRead"],
        "cache_creation_input_tokens": totals["cacheWrite"],
        "output_tokens": totals["output"],
        "usd": sum(costs) if costs else None,
    }


def _served_models(
    events: list[dict[str, Any]], assistant: list[dict[str, Any]], requests: int
) -> tuple[str | None, ...]:
    """The model each response reported, None for each response that reported none.

    ``response_model`` events carry the provider's own word for each request, and
    Pi's ``responseModel`` is added when a message carries it. A request that
    failed owes no report. With one assistant message per request the two are
    matched in order; otherwise every request without a report counts as silent,
    because a failed one cannot be told from a silent one.
    """
    reports = [
        (data.get("request"), data["model"])
        for data in ((e.get("data") or {}) for e in events if e.get("name") == "response_model")
        if data.get("model")
    ]
    reported = {request for request, _ in reports}
    completed = {
        number: message
        for number, message in enumerate(assistant, 1)
        if message.get("stopReason") not in {"error", "aborted"}
    }
    if requests == len(assistant):
        silent = len(completed.keys() - reported)
    else:
        silent = max(requests, len(completed)) - len(reported)
    return (
        *(model for _, model in reports),
        *(m["responseModel"] for m in completed.values() if m.get("responseModel")),
        *([None] * max(0, silent)),
    )


def salvage_epoch(artifact_dir: Path, session_dir: Path) -> dict[str, Any]:
    """Whatever cost and response facts survive of an epoch that did not parse.

    Never raises on damaged artifacts: a line that cannot be read is skipped, and
    a session with no readable assistant message returns nothing, so its cost stays
    unknown instead of zero. Used only for the attempt record.
    """

    def records(path: Path) -> list[dict[str, Any]]:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").split("\n")
        except OSError:
            return []
        found = []
        for line in lines:
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                found.append(value)
        return found

    sessions = sorted(session_dir.glob("*.jsonl"))
    try:
        start = json.loads((artifact_dir / "session_start.json").read_text(encoding="utf-8"))
        sessions = [Path(start["sessionFile"])]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    assistant = []
    for message in (r.get("message") for path in sessions for r in records(path)):
        if isinstance(message, dict) and message.get("role") == "assistant":
            try:
                _usage([message])
                assistant.append(message)
            except (AttributeError, TypeError, ValueError):
                assistant.append({**message, "usage": None})
    if not assistant:
        return {}
    return {
        **_usage(assistant),
        "stop_reason": assistant[-1].get("stopReason"),
        "served_models": _served_models(
            records(artifact_dir / "events.jsonl"),
            assistant,
            len(list((artifact_dir / "requests").glob("request-*.json"))),
        ),
    }


def parse_epoch(spec: EpochSpec) -> tuple[ParsedSample, ParseReport]:
    """Parse one epoch's artifacts into a ParsedSample (+ audit report).

    Pure: reads artifacts, writes nothing. Every refusal is a PiParseError
    subclass raised BEFORE the sample exists, so a defective epoch never
    reaches ``write_paired_evidence`` at all.

    :param spec: the launcher's complete prior knowledge of the epoch,
        including the oracle outcome (``score_value``) measured against the
        epoch's final filesystem.
    """
    capture_dir = spec.artifact_dir
    session_start = _load_json(capture_dir / "session_start.json", what="session_start")
    agent_start = _load_json(capture_dir / "agent_start.json", what="agent_start")
    events_path = capture_dir / "events.jsonl"
    if not events_path.is_file():
        raise CaptureIncompleteError(f"missing events stream: {events_path}")
    events: list[dict[str, Any]] = []
    for lineno, line in enumerate(events_path.read_text(encoding="utf-8").split("\n"), 1):
        if not line.strip():
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise CaptureIncompleteError(
                f"malformed events stream {events_path} line {lineno}: {exc}"
            ) from exc
    if not any(e.get("name") == "session_shutdown" for e in events):
        raise CaptureIncompleteError(
            f"events stream {events_path} has no session_shutdown; the epoch "
            "did not terminate cleanly"
        )

    payloads = _request_payloads(capture_dir)

    session_file = session_start.get("sessionFile")
    if not isinstance(session_file, str) or not session_file:
        raise CaptureIncompleteError("session_start.json records no sessionFile")
    header, session_entries = _load_session_entries(Path(session_file))
    session_id = str(header.get("id") or "")
    session_cwd = Path(str(session_start.get("cwd") or header.get("cwd") or "."))

    # --- adapter-owned pre-ingest gates (fail closed) ----------------------
    roster_attested = _attest_roster(agent_start, spec.expected_roster)
    subjects = _verify_identity(
        session_entries=session_entries,
        events=events,
        agent_start=agent_start,
        expected_provider=spec.expected_provider,
        expected_model=spec.expected_model,
        expected_thinking=spec.expected_thinking_level,
    )

    # --- status ------------------------------------------------------------
    assistant = [
        (e.get("message") or {})
        for e in session_entries
        if e.get("type") == "message" and (e.get("message") or {}).get("role") == "assistant"
    ]
    agent_ended = any(e.get("name") == "agent_end" for e in events)
    terminal = assistant[-1] if assistant else {}
    # An earlier turn can stop successfully before the epoch's last turn fails.
    status = "success" if agent_ended and terminal.get("stopReason") == "stop" else "error"

    exposed = _detect_exposure(payloads[0], spec, cwd=session_cwd)

    # --- invocation: registered Pi realization -------------------------------
    invoked, channels_fired = _detect_invocation(
        session_entries=session_entries,
        events=events,
        skill_md_path=spec.skill_dir / "SKILL.md",
        skill_body=_skill_md_body(spec.skill_dir),
        session_cwd=session_cwd,
    )

    # --- usage + output ------------------------------------------------------
    final_text = ""
    if agent_ended:
        final_text = "".join(
            block.get("text", "")
            for block in (terminal.get("content") or ())
            if isinstance(block, dict) and block.get("type") == "text"
        )

    served = _served_models(events, assistant, len(payloads))
    subject_model = subjects[0] if subjects else f"{spec.expected_provider}/{spec.expected_model}"

    sample = ParsedSample(
        condition=spec.condition,
        skill_name=spec.skill_name,
        epoch=spec.epoch,
        scorer_name=spec.scorer_name,
        score_value=spec.score_value,
        invoked_skill=invoked,
        exposed_skill=exposed,
        output_text=final_text,
        subject_model=subject_model,
        harness_pin_json=spec.pin.canonical_json(),
        harness_pin_fingerprint=spec.pin.fingerprint(),
        **_usage(assistant),
        served_model=served[-1] if served else None,
        stop_reason=terminal.get("stopReason"),
        served_models=served,
        # Pi's own lifecycle event, not the stop reason. A capture with no
        # session_shutdown was refused above.
        termination="agent_finished" if agent_ended else None,
    )
    report = ParseReport(
        session_id=session_id,
        status=status,
        exposed_skill=exposed,
        exposure_surface=EXPOSURE_SURFACE,
        invoked_skill=invoked,
        invocation_channels_fired=channels_fired,
        distinct_subject_models=tuple(subjects),
        assistant_messages=len(assistant),
        provider_requests=len(payloads),
        roster_attested=roster_attested,
    )
    return sample, report


def build_parsed_log(
    spec_condition: Literal["full", "null"],
    samples: tuple[ParsedSample, ...],
    *,
    session_ids: tuple[str, ...],
    created: str,
    status: str,
    skill_name: str,
) -> ParsedEvalLog:
    """Assemble one arm's ParsedEvalLog from its parsed epoch samples.

    ``task_id`` derives from the arm's session ids, so a re-ingested pair
    reproduces the same deterministic run id and ``AlreadyIngestedError``
    keeps its idempotency semantics.
    """
    task_id = (
        "pi-" + hashlib.sha256(("|".join(sorted(session_ids))).encode("utf-8")).hexdigest()[:32]
    )
    return ParsedEvalLog(
        task_name=f"pi:{skill_name}-{spec_condition}",
        task_id=task_id,
        created=created,
        status=status,
        samples=samples,
    )
