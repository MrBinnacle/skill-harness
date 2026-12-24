"""Pi completeness shapes that ``test_subject_pi_runner.py`` does not pin (#889).

Each case drives the real ``run_paired_evaluation`` with ``FakePi`` and then
reshapes one arm's session file the way a Pi runtime could have left it.

Observed with Pi 1.8.0 against a local OpenAI-compatible stub (no paid call):
a transient provider error that the agent retried records assistant stop
reasons ``["error", "stop"]``, exits 0 and fires ``agent_end`` twice. That
epoch completed, so it must stay admissible: completeness reads the final
assistant turn, not every turn.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from skill_harness.subject.ingest import NoEligiblePairsError
from skill_harness.subject.pi.runner import run_paired_evaluation
from tests import test_subject_pi_runner as runner_tests
from tests.test_subject_pi_runner import FakePi, _install, _spec

conn = runner_tests.conn
skills = runner_tests.skills

Entries = list[dict[str, Any]]


def _is_assistant(entry: dict[str, Any]) -> bool:
    return entry.get("type") == "message" and entry["message"].get("role") == "assistant"


def _without_assistant_turns(entries: Entries) -> Entries:
    return [e for e in entries if not _is_assistant(e)]


def _retried_error_before_final_stop(entries: Entries) -> Entries:
    final = entries[-1]
    error = {
        **final,
        "id": "a8",
        "parentId": entries[-2]["id"],
        "message": {**final["message"], "stopReason": "error", "content": []},
    }
    return [*entries[:-1], error, final]


def _session_file(capture: Path) -> Path:
    return Path(json.loads((capture / "session_start.json").read_text())["sessionFile"])


def _assistant_stop_reasons(capture: Path) -> list[str]:
    entries = [json.loads(x) for x in _session_file(capture).read_text().splitlines()[1:]]
    return [e["message"]["stopReason"] for e in entries if _is_assistant(e)]


class ReshapingPi(FakePi):
    """FakePi that rewrites one arm's session entries after FakePi writes them."""

    def __init__(self, *, arm: str, reshape: Callable[[Entries], Entries], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.arm = arm
        self.reshape = reshape
        self.reshaped: list[Path] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        result = super().__call__(argv, **kwargs)
        capture_dir = (kwargs.get("env") or {}).get("PI_CAPTURE_DIR")
        if capture_dir is None or self.arm not in Path(capture_dir).name:
            return result
        session_file = _session_file(Path(capture_dir))
        header, *entries = session_file.read_text().splitlines()
        reshaped = self.reshape([json.loads(x) for x in entries])
        session_file.write_text("\n".join([header, *map(json.dumps, reshaped)]) + "\n")
        self.reshaped.append(Path(capture_dir))
        return result


def _reshaping_fake(
    tmp_path: Path, skills: tuple[Path, Path], arm: str, reshape: Callable[[Entries], Entries]
) -> ReshapingPi:
    treatment, baseline = skills
    return ReshapingPi(
        arm=arm,
        reshape=reshape,
        root=tmp_path,
        skill_dir=treatment,
        treatment_name="rebase-trap",
        roster_names=["baseline-skill", "rebase-trap"],
        roster_paths={"baseline-skill": baseline, "rebase-trap": treatment},
    )


def _row_counts(conn: sqlite3.Connection) -> list[int]:
    return [
        conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in ("runs", "oracle_verdicts", "samples")
    ]


@pytest.mark.parametrize("arm", ["full", "null"])
def test_epoch_without_an_assistant_turn_refuses_before_evidence(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    arm: str,
) -> None:
    """No terminal turn is a typed refusal, not an IndexError."""
    fake = _reshaping_fake(tmp_path, skills, arm, _without_assistant_turns)
    _install(monkeypatch, fake)

    with pytest.raises(NoEligiblePairsError, match=rf"{arm} stop_reason_missing"):
        run_paired_evaluation(_spec(tmp_path, skills), conn)

    assert _assistant_stop_reasons(fake.reshaped[0]) == []
    assert _row_counts(conn) == [0, 0, 0]


ADMITTED: dict[str, tuple[Callable[[Entries], Entries], list[str]]] = {
    "tool_continuation_then_final_stop": (lambda entries: entries, ["toolUse", "stop"]),
    "retried_error_then_final_stop": (
        _retried_error_before_final_stop,
        ["toolUse", "error", "stop"],
    ),
}


@pytest.mark.parametrize("shape", sorted(ADMITTED))
def test_final_stop_after_earlier_turns_is_admitted(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    shape: str,
) -> None:
    reshape, stop_reasons = ADMITTED[shape]
    fake = _reshaping_fake(tmp_path, skills, "full", reshape)
    _install(monkeypatch, fake)

    result = run_paired_evaluation(_spec(tmp_path, skills), conn)

    assert _assistant_stop_reasons(fake.reshaped[0]) == stop_reasons
    assert result.admissibility_state == "admissible"
    assert _row_counts(conn) == [1, 1, 2]
