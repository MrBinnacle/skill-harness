"""The registered pair-eligibility policy and the launched-epoch record (#966).

Deterministic fixtures only: ``FakePi`` stands in for the Pi binary, and the
Inspect logs come from ``mockllm``. Nothing here reaches a provider.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from importlib.util import find_spec
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from skill_harness.cli.main import cli
from skill_harness.storage.migrations import open_evidence
from skill_harness.storage.repositories.evidence.paired_attempts import list_attempts
from skill_harness.subject.ingest import (
    AlreadyIngestedError,
    NoEligiblePairsError,
    NullArmContaminationError,
    PairedLogMismatchError,
    ParsedEvalLog,
    UnmeasurableEpoch,
    ingest_paired_eval_logs,
    write_paired_evidence,
)
from skill_harness.subject.paired_eligibility import (
    EligibilityRuleError,
    EpochFacts,
    ModelIdentity,
    PairedEligibilityRule,
    UnmeasurableReason,
    assess_epoch,
    rule_from_mapping,
)
from skill_harness.subject.pi import runner as pi_runner
from skill_harness.subject.pi.parser import MidEpochIdentityChangeError, _served_models
from skill_harness.subject.pi.runner import (
    EligibilityNotRegisteredError,
    PairedRunSpec,
    RecoveryError,
    StudyAlreadyLaunchedError,
    recover_paired_evaluation,
    run_paired_evaluation,
)
from tests import test_cli_paired_gate2 as gate2_tests
from tests import test_subject_pi_runner as runner_tests
from tests.test_subject_pi import MODEL
from tests.test_subject_pi_runner import RULE, FakePi, _config_json, _install, _spec

conn = runner_tests.conn
skills = runner_tests.skills

FALLBACK = "anthropic/claude-haiku-4.5"
ROUTING = PairedEligibilityRule(
    comparison="routing-policy",
    served_model=MODEL,
    fallback_models=(FALLBACK,),
    accepted_stop_reasons=("stop",),
)


# ---------------------------------------------------------------------------
# The rule: three questions, answered separately
# ---------------------------------------------------------------------------


def _facts(**overrides: Any) -> EpochFacts:
    values: dict[str, Any] = {
        "condition": "full",
        "epoch": 0,
        "score": 0.0,
        "termination": "agent_finished",
        "stop_reason": "stop",
        "served_models": (MODEL,),
    }
    return EpochFacts(**{**values, **overrides})


def test_a_failed_task_is_a_valid_outcome() -> None:
    assessed = assess_epoch(_facts(score=0.0), RULE)
    assert assessed.unmeasurable is None
    assert assessed.eligible


@pytest.mark.parametrize("stop", ["max_tokens", "length"])
def test_a_token_limit_stop_counts_when_registered(stop: str) -> None:
    """Truncation can be a treatment effect, so it is not dropped by default."""
    assert assess_epoch(_facts(stop_reason=stop), RULE).eligible


@pytest.mark.parametrize("missing", ["exclude", "count-if-bounded"])
@pytest.mark.parametrize("rule", [RULE, ROUTING], ids=["fixed", "routing"])
@pytest.mark.parametrize("served", [(), (None,), (MODEL, None)])
def test_an_unreported_model_never_qualifies(
    served: tuple[str | None, ...], rule: PairedEligibilityRule, missing: str
) -> None:
    rule = PairedEligibilityRule(**{**rule.model_dump(), "missing_stop_reason": missing})
    assessed = assess_epoch(_facts(served_models=served), rule)
    assert assessed.identity is ModelIdentity.NOT_REPORTED
    assert assessed.unmeasurable is None, "the task outcome is still a valid outcome"
    assert assessed.exclusion == "served_model_not_reported"


def test_a_fallback_counts_only_when_registered() -> None:
    fell_back = _facts(served_models=(MODEL, FALLBACK))
    assert assess_epoch(fell_back, RULE).exclusion == "served_model_mismatch"
    allowed = assess_epoch(fell_back, ROUTING)
    assert allowed.identity is ModelIdentity.REGISTERED_FALLBACK
    assert allowed.eligible
    other = _facts(served_models=(MODEL, "openai/gpt-5"))
    assert assess_epoch(other, ROUTING).identity is ModelIdentity.MISMATCH


@pytest.mark.parametrize(
    ("termination", "missing", "reason"),
    [
        ("agent_finished", "exclude", UnmeasurableReason.STOP_REASON_MISSING),
        ("agent_finished", "count-if-bounded", None),
        ("limit:time", "count-if-bounded", None),
        (None, "count-if-bounded", UnmeasurableReason.NO_TERMINATION_BOUNDARY),
    ],
)
@pytest.mark.parametrize("stop", [None, "unknown"])
def test_a_missing_stop_reason_needs_an_independent_boundary(
    termination: str | None, missing: str, reason: UnmeasurableReason | None, stop: str | None
) -> None:
    rule = PairedEligibilityRule(**{**RULE.model_dump(), "missing_stop_reason": missing})
    facts = _facts(stop_reason=stop, termination=termination)
    assert assess_epoch(facts, rule).unmeasurable is reason


def test_a_missing_stop_reason_needs_a_score() -> None:
    rule = PairedEligibilityRule(**{**RULE.model_dump(), "missing_stop_reason": "count-if-bounded"})
    assessed = assess_epoch(_facts(stop_reason=None, score=None), rule)
    assert assessed.unmeasurable is UnmeasurableReason.ORACLE_FAILED


def test_a_content_filter_stop_with_a_scored_filesystem_follows_the_rule() -> None:
    filtered = _facts(stop_reason="content_filter", score=1.0)
    assert assess_epoch(filtered, RULE).unmeasurable is UnmeasurableReason.STOP_REASON_NOT_ACCEPTED
    accepting = PairedEligibilityRule(
        **{**RULE.model_dump(), "accepted_stop_reasons": ("stop", "content_filter")}
    )
    assert assess_epoch(filtered, accepting).eligible


def test_a_rule_that_is_not_a_mapping_is_refused() -> None:
    raw: Any = None
    with pytest.raises(EligibilityRuleError, match="must be a mapping"):
        rule_from_mapping(raw)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"fallback_models": FALLBACK}, "fixed-model comparison allows no fallback"),
        ({"comparison": "routing-policy"}, "must name its fallback_models"),
        ({"accepted_stop_reasons": "stop, error"}, "not task terminations"),
        ({"accepted_stop_reasons": "stop, unknown"}, "not task terminations"),
        ({"missing_served_model": "count"}, "missing_served_model"),
        ({"served_model": None}, "served_model"),
    ],
)
def test_a_rule_that_contradicts_itself_is_refused(change: dict[str, Any], message: str) -> None:
    raw = {
        "comparison": "fixed-model",
        "served_model": MODEL,
        "fallback_models": "none",
        "accepted_stop_reasons": "stop, max_tokens",
    }
    assert rule_from_mapping(raw) == RULE
    with pytest.raises(EligibilityRuleError, match=message):
        rule_from_mapping({**raw, **change})


# ---------------------------------------------------------------------------
# Pi lane: every launched epoch is kept
# ---------------------------------------------------------------------------

Key = tuple[str, int]
Shape = Callable[[Path], int | None]


class ScriptedPi(FakePi):
    """FakePi that prices each response and reshapes named (arm, epoch) captures.

    A shape receives the capture directory after a normal epoch was written. It
    may return an exit code or raise what the subprocess layer would have raised.
    ``failing`` names the epochs whose oracle fails.
    """

    shapes: dict[Key, Shape]
    failing: frozenset[Key]
    current: Key

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        result = super().__call__(argv, **kwargs)
        capture_dir = (kwargs.get("env") or {}).get("PI_CAPTURE_DIR")
        if "bash" in argv and capture_dir is None:
            return subprocess.CompletedProcess(argv, int(self.current in self.failing), "", "")
        if capture_dir is None:
            return result
        capture = Path(capture_dir)
        self.current = (capture.name, int(capture.parent.name.removeprefix("epoch-")))
        _edit_session(capture, _price)
        shape = self.shapes.get(self.current)
        code = shape(capture) if shape is not None else None
        return subprocess.CompletedProcess(argv, code or 0, "", "")


def _pi(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    skills: tuple[Path, Path],
    shapes: dict[Key, Shape] | None = None,
    failing: frozenset[Key] = frozenset(),
    **kwargs: Any,
) -> ScriptedPi:
    treatment, baseline = skills
    fake = ScriptedPi(
        root=tmp_path,
        skill_dir=treatment,
        treatment_name="rebase-trap",
        roster_names=["baseline-skill", "rebase-trap"],
        roster_paths={"baseline-skill": baseline, "rebase-trap": treatment},
        **kwargs,
    )
    fake.shapes = shapes or {}
    fake.failing = failing
    _install(monkeypatch, fake)
    return fake


def _session_path(capture: Path) -> Path:
    return Path(json.loads((capture / "session_start.json").read_text())["sessionFile"])


def _edit_session(capture: Path, edit: Callable[[dict[str, Any]], None]) -> None:
    path = _session_path(capture)
    entries = [json.loads(line) for line in path.read_text().splitlines()]
    for entry in entries:
        message = entry.get("message") or {}
        if message.get("role") == "assistant":
            edit(message)
    path.write_text("\n".join(map(json.dumps, entries)) + "\n")


def _price(message: dict[str, Any]) -> None:
    message["usage"]["cost"] = {"total": 0.25}


def _last_stop(reason: str) -> Shape:
    def shape(capture: Path) -> None:
        def edit(message: dict[str, Any]) -> None:
            if message["stopReason"] != "toolUse":
                message["stopReason"] = reason

        _edit_session(capture, edit)

    return shape


def _served(*models: str) -> Shape:
    """Replace what the provider's responses reported."""

    def shape(capture: Path) -> None:
        path = capture / "events.jsonl"
        events = [json.loads(line) for line in path.read_text().splitlines()]
        events = [e for e in events if e["name"] != "response_model"]
        reports = [
            {"name": "response_model", "data": {"request": i, "model": model}}
            for i, model in enumerate(models, 1)
        ]
        path.write_text("\n".join(map(json.dumps, [*reports, *events])) + "\n")

    return shape


def _broken_capture(capture: Path) -> None:
    (capture / "agent_start.json").write_text("{not JSON")


def _timeout(capture: Path) -> None:
    raise subprocess.TimeoutExpired(cmd="pi", timeout=1)


class Killed(BaseException):
    """The process dying: nothing in the runner may handle it."""


def _killed(capture: Path) -> None:
    raise Killed


def _config(conn: sqlite3.Connection) -> dict[str, Any]:
    ((raw,),) = conn.execute("SELECT config_json FROM runs").fetchall()
    config: dict[str, Any] = json.loads(raw)
    return config


def _count(conn: sqlite3.Connection, table: str) -> int:
    return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def _endings(conn: sqlite3.Connection) -> dict[Key, str]:
    return {
        (r["condition"], r["epoch"]): (
            "unsettled"
            if r["outcome"] is None
            else r["unmeasurable_reason"] or ("eligible" if r["eligible"] else r["model_identity"])
        )
        for r in list_attempts(conn)
    }


def test_the_launch_is_committed_before_the_epoch_starts(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read from a second connection, so an uncommitted row would not be seen."""
    seen: list[dict[Key, str]] = []

    def look(capture: Path) -> None:
        other = open_evidence(tmp_path / "evidence.db")
        seen.append(_endings(other))
        other.close()

    _pi(monkeypatch, tmp_path, skills, {("full", 0): look, ("null", 0): look})
    run_paired_evaluation(_spec(tmp_path, skills), conn)

    assert seen == [
        {("full", 0): "unsettled"},
        {("full", 0): "eligible", ("null", 0): "unsettled"},
    ]
    assert _endings(conn) == {("full", 0): "eligible", ("null", 0): "eligible"}


def test_one_arm_exclusion_drops_the_pair_and_keeps_the_epoch(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _pi(monkeypatch, tmp_path, skills, {("null", 1): _served()}, frozenset({("null", 0)}))
    run_paired_evaluation(_spec(tmp_path, skills, n_pairs=3), conn)

    assert len(fake.epoch_launches) == 6
    config = _config(conn)
    assert config["paired_cells"] == dict(both_pass=1, full_only=1, null_only=0, both_fail=0)
    block = config["eligibility"]
    assert (block["attempted_pairs"], block["eligible_pairs"]) == (3, 2)
    assert block["excluded_pairs"] == [
        {"epoch": 1, "full": None, "null": "served_model_not_reported"}
    ]
    assert block["arms"]["full"]["excluded"] == {}
    assert block["arms"]["null"]["excluded"] == {"served_model_not_reported": 1}
    # The epoch is still stored as a sample, marked out of the comparison.
    assert _count(conn, "samples") == 6
    assert _count(conn, "oracle_verdicts") == 2
    refused = conn.execute(
        "SELECT condition, sample_index FROM samples WHERE admission = 'refused' ORDER BY 1"
    ).fetchall()
    assert [tuple(r) for r in refused] == [("full", 1), ("null", 1)]


def test_equal_exclusion_counts_on_different_pairs_are_listed(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One exclusion per arm costs two pairs and is not presented as balanced."""
    shapes = {("full", 1): _last_stop("aborted"), ("null", 2): _served("openai/gpt-5")}
    _pi(monkeypatch, tmp_path, skills, shapes)
    run_paired_evaluation(_spec(tmp_path, skills, n_pairs=3), conn)

    block = _config(conn)["eligibility"]
    assert block["eligible_pairs"] == 1
    assert [sum(block["arms"][arm]["excluded"].values()) for arm in ("full", "null")] == [1, 1]
    assert block["excluded_pairs"] == [
        {"epoch": 1, "full": "stop_reason_not_accepted", "null": None},
        {"epoch": 2, "full": None, "null": "served_model_mismatch"},
    ]


@pytest.mark.parametrize(
    ("shape", "reason"),
    [
        (_timeout, "no_termination_boundary"),
        (lambda capture: 1, "harness_failure"),
        (_broken_capture, "capture_unparsed"),
        (_last_stop("error"), "stop_reason_not_accepted"),
    ],
    ids=["timeout", "nonzero-exit", "unparsed", "provider-error"],
)
def test_an_apparatus_failure_keeps_its_cost_and_the_run_goes_on(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    shape: Shape,
    reason: str,
) -> None:
    fake = _pi(monkeypatch, tmp_path, skills, {("full", 0): shape})
    run_paired_evaluation(_spec(tmp_path, skills, n_pairs=2), conn)

    assert len(fake.epoch_launches) == 4
    assert _endings(conn)["full", 0] == reason
    (row,) = [r for r in list_attempts(conn) if (r["condition"], r["epoch"]) == ("full", 0)]
    assert row["usd"] == 0.5, "two responses at 0.25"
    assert _config(conn)["paired_cells"]["both_pass"] == 1


def test_a_token_limit_stop_reaches_the_verdict(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pi(
        monkeypatch, tmp_path, skills, {("full", 0): _last_stop("length")}, frozenset({("full", 0)})
    )
    run_paired_evaluation(_spec(tmp_path, skills), conn)
    assert _config(conn)["paired_cells"]["null_only"] == 1


def test_a_registered_fallback_reaches_the_verdict(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pi(monkeypatch, tmp_path, skills, {("full", 0): _served(MODEL, FALLBACK)})
    run_paired_evaluation(replace(_spec(tmp_path, skills), eligibility=ROUTING), conn)
    block = _config(conn)["eligibility"]
    assert block["rule"]["comparison"] == "routing-policy"
    assert block["arms"]["full"]["model_identity"] == {"registered_fallback": 1}


def test_no_eligible_pair_writes_no_run_and_keeps_every_attempt(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pi(monkeypatch, tmp_path, skills, {("full", 0): _served(), ("null", 1): _served()})
    with pytest.raises(NoEligiblePairsError, match="epoch 1: full eligible, null served_model"):
        run_paired_evaluation(_spec(tmp_path, skills, n_pairs=2), conn)
    assert _count(conn, "runs") == 0
    assert len(_endings(conn)) == 4
    assert sum(r["usd"] for r in list_attempts(conn)) == 1.5


def test_contamination_still_refuses_and_keeps_the_attempts(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The contaminated Null epoch is itself excluded; the guard still reads it."""
    _pi(monkeypatch, tmp_path, skills, {("null", 0): _served()}, null_exposed=True)
    with pytest.raises(NullArmContaminationError):
        run_paired_evaluation(_spec(tmp_path, skills, n_pairs=2), conn)
    assert _count(conn, "runs") == 0
    assert len(_endings(conn)) == 4


@pytest.mark.parametrize(
    "rule", [None, PairedEligibilityRule(**{**RULE.model_dump(), "served_model": FALLBACK})]
)
def test_a_missing_or_foreign_rule_refuses_before_spend(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    rule: PairedEligibilityRule | None,
) -> None:
    fake = _pi(monkeypatch, tmp_path, skills)
    with pytest.raises(EligibilityNotRegisteredError):
        run_paired_evaluation(replace(_spec(tmp_path, skills), eligibility=rule), conn)
    assert not fake.spent
    assert list_attempts(conn) == []


# ---------------------------------------------------------------------------
# Recovery
# ---------------------------------------------------------------------------


def _crash(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    at: Key,
) -> tuple[ScriptedPi, PairedRunSpec]:
    fake = _pi(monkeypatch, tmp_path, skills, {at: _killed}, frozenset({("null", 0)}))
    spec = _spec(tmp_path, skills, n_pairs=2)
    with pytest.raises(Killed):
        run_paired_evaluation(spec, conn)
    assert _endings(conn)[at] == "unsettled"
    return fake, spec


def test_recovery_after_a_crash_in_the_last_epoch_writes_the_evidence(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, spec = _crash(monkeypatch, tmp_path, skills, conn, ("null", 1))
    launches = len(fake.epoch_launches)

    report = recover_paired_evaluation(spec, conn)

    assert len(fake.epoch_launches) == launches, "recovery launched an epoch"
    assert (report.launched, report.planned, report.settled_now) == (4, 4, 1)
    assert report.result is not None
    config = _config(conn)
    assert config["paired_cells"] == dict(both_pass=0, full_only=1, null_only=0, both_fail=0)
    assert config["eligibility"]["excluded_pairs"] == [
        {"epoch": 1, "full": None, "null": "interrupted"}
    ]
    (row,) = [r for r in list_attempts(conn) if r["settled_by"] == "recovery"]
    assert (row["condition"], row["epoch"], row["usd"]) == ("null", 1, 0.25)
    with pytest.raises(AlreadyIngestedError):
        recover_paired_evaluation(spec, conn)


def test_recovery_of_a_part_launched_run_settles_cost_and_writes_no_evidence(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, spec = _crash(monkeypatch, tmp_path, skills, conn, ("full", 1))
    report = recover_paired_evaluation(spec, conn)
    assert (report.launched, report.planned, report.result) == (3, 4, None)
    assert _endings(conn)["full", 1] == "interrupted"
    assert _count(conn, "runs") == 0
    assert recover_paired_evaluation(spec, conn).settled_now == 0


def test_recovery_after_a_failed_ingest_writes_what_the_run_would_have(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pi(monkeypatch, tmp_path, skills, {("null", 1): _broken_capture}, frozenset({("null", 0)}))
    spec = _spec(tmp_path, skills, n_pairs=2)

    def disk_full(**_: Any) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr(pi_runner, "write_paired_evidence", disk_full)
        with pytest.raises(OSError, match="disk full"):
            run_paired_evaluation(spec, conn)
    assert _count(conn, "runs") == 0
    assert "unsettled" not in _endings(conn).values()
    recovered = recover_paired_evaluation(spec, conn)
    assert (recovered.settled_now, recovered.result is not None) == (0, True)
    config = _config(conn)

    # The same launches without the failure, into another store.
    clean = open_evidence(tmp_path / "clean.db")
    try:
        run_paired_evaluation(replace(spec, artifact_root=tmp_path / "again"), clean)
        uninterrupted = _config(clean)
    finally:
        clean.close()
    del config["runner"]["study_id"], uninterrupted["runner"]["study_id"]
    for block in (config, uninterrupted):
        block.pop("full_log", None)
        block.pop("null_log", None)
    assert config["paired_cells"] == uninterrupted["paired_cells"]
    assert config["eligibility"] == uninterrupted["eligibility"]
    assert config["runner"] == uninterrupted["runner"]


def test_the_record_survives_a_process_that_exits_without_cleanup(tmp_path: Path) -> None:
    """A real child process dies mid-epoch; this process reads what it committed."""
    child = f"""
import os, sys
from pathlib import Path
import pytest
from tests import test_paired_eligibility as t
root = Path({str(tmp_path)!r})
skills = t.skills.__wrapped__(root) if hasattr(t.skills, "__wrapped__") else None
if skills is None:
    skills = t.skills._get_wrapped_function()(root)
patch = pytest.MonkeyPatch()
t._pi(patch, root, skills, {{("null", 0): lambda capture: os._exit(9)}})
t.run_paired_evaluation(t._spec(root, skills), t.open_evidence(root / "evidence.db"))
"""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(Path.cwd()), *sys.path])}
    done = subprocess.run(
        [sys.executable, "-c", child], env=env, capture_output=True, text=True, check=False
    )
    assert done.returncode == 9, done.stderr
    survivor = open_evidence(tmp_path / "evidence.db")
    try:
        assert _endings(survivor) == {("full", 0): "eligible", ("null", 0): "unsettled"}
        (full,) = [r for r in list_attempts(survivor) if r["condition"] == "full"]
        assert full["usd"] == 0.5
    finally:
        survivor.close()


def test_an_artifact_root_is_launched_once(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, spec = _crash(monkeypatch, tmp_path, skills, conn, ("full", 1))
    launches = len(fake.epoch_launches)
    with pytest.raises(StudyAlreadyLaunchedError):
        run_paired_evaluation(spec, conn)
    assert len(fake.epoch_launches) == launches


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"eligibility": ROUTING}, "neither can change after launch"),
        ({"n_pairs": 3}, "neither can change after launch"),
        ({"oracle_command": "false"}, "cannot be written as evidence for this config"),
        ({"prompt": "Another task."}, "cannot be written as evidence for this config"),
    ],
)
def test_recovery_refuses_a_changed_study(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, Any],
    message: str,
) -> None:
    _, spec = _crash(monkeypatch, tmp_path, skills, conn, ("null", 1))
    with pytest.raises(RecoveryError, match=message):
        recover_paired_evaluation(replace(spec, **change), conn)
    assert _count(conn, "runs") == 0


def test_a_guard_refusal_is_settled_and_never_recovered_into_evidence(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def other_model(capture: Path) -> None:
        path = capture / "agent_start.json"
        start = json.loads(path.read_text())
        start["model"]["id"] = "another-model"
        path.write_text(json.dumps(start))

    _pi(monkeypatch, tmp_path, skills, {("null", 0): other_model})
    spec = _spec(tmp_path, skills)
    with pytest.raises(MidEpochIdentityChangeError):
        run_paired_evaluation(spec, conn)
    assert _endings(conn)["null", 0] == "guard_refused"
    with pytest.raises(RecoveryError, match="a guard refused null epoch 0"):
        recover_paired_evaluation(spec, conn)


def test_the_cli_recovers_and_lists_without_launching(
    tmp_path: Path, skills: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "evidence.db"
    store = open_evidence(db)
    fake, spec = _crash(monkeypatch, tmp_path, skills, store, ("null", 1))
    store.close()
    launches = len(fake.epoch_launches)
    config = tmp_path / "pi-config.json"
    config.write_text(_config_json(spec), encoding="utf-8")
    listing = ["run", "paired-attempts", "--evidence-db", str(db)]

    before = CliRunner().invoke(cli, listing)
    assert "epoch 1 null: ending unknown; cost not reported" in before.output

    args = ["run", "pi-paired", str(config), "--evidence-db", str(db)]
    args += ["--runtime-db", str(tmp_path / "runtime.db")]
    both = CliRunner().invoke(cli, [*args, "--execute", "--recover"])
    assert both.exit_code == 2
    recovered = CliRunner().invoke(cli, [*args, "--recover"])
    assert recovered.exit_code == 0, recovered.output
    assert "Closed 1 open epoch(s) as interrupted." in recovered.output
    assert "Pair written." in recovered.output

    after = CliRunner().invoke(cli, listing)
    assert after.exit_code == 0, after.output
    assert "4 of 4 epochs launched" in after.output
    assert "epoch 1 null: excluded, interrupted; $0.2500" in after.output
    assert "recorded cost $1.5000\n" in after.output
    assert len(fake.epoch_launches) == launches


# ---------------------------------------------------------------------------
# The paired verdict
# ---------------------------------------------------------------------------

_RULE_LINES = (
    "eligibility:\n  comparison: fixed-model\n  served_model: claude-sonnet-5\n"
    "  accepted_stop_reasons: stop, max_tokens\n"
)
_RAT_RULE = {
    "comparison": "fixed-model",
    "served_model": "claude-sonnet-5",
    "accepted_stop_reasons": ["stop", "max_tokens"],
    "fallback_models": [],
    "missing_stop_reason": "exclude",
}


def _read_verdict(
    tmp_path: Path,
    cells: dict[str, int],
    full_excluded: list[int],
    null_excluded: list[int],
    *,
    rule: dict[str, Any] | None = _RAT_RULE,
    registered: bool = True,
    n: int = 16,
    trap: dict[str, Any] | None = None,
) -> tuple[int, str]:
    db = tmp_path / "evidence.db"
    store = open_evidence(db)
    gate2_tests._insert_skill(store)
    if trap is None:
        gate2_tests._seed_run(store, "seed", **cells)  # type: ignore[arg-type]
    else:
        gate2_tests._seed_run_424(store, "seed", **cells, **trap)  # type: ignore[arg-type]
    config = json.loads(store.execute("SELECT config_json FROM runs").fetchone()[0])
    excluded = sorted({*full_excluded, *null_excluded})
    if rule is not None:
        config["eligibility"] = {
            "rule": rule,
            "attempted_pairs": n,
            "eligible_pairs": n - len(excluded),
            "arms": {
                arm: {
                    "attempted": n,
                    "eligible": n - len(epochs),
                    "excluded": {"stop_reason_not_accepted": len(epochs)} if epochs else {},
                }
                for arm, epochs in (("full", full_excluded), ("null", null_excluded))
            },
            "excluded_pairs": [
                {
                    "epoch": e,
                    "full": "stop_reason_not_accepted" if e in full_excluded else None,
                    "null": "stop_reason_not_accepted" if e in null_excluded else None,
                }
                for e in excluded
            ],
        }
    store.execute(
        "INSERT INTO runs (run_id, skill_id, run_kind, config_json, started_at) "
        "SELECT 'read', skill_id, run_kind, ?, started_at FROM runs",
        (json.dumps(config),),
    )
    store.commit()
    store.close()
    rat = tmp_path / "RAT-0001-test.md"
    (gate2_tests._write_rat if trap is None else gate2_tests._write_rat_424)(rat, n=n)
    if registered:
        text = rat.read_text().replace("gamma:", f"{_RULE_LINES}gamma:", 1)
        rat.write_text(text)
    value_class = "transformative-lift" if trap is None else "trap-discipline"
    args = ["run", "evaluate-paired", "read", str(rat), value_class]
    result = CliRunner().invoke(cli, [*args, "--evidence-db", str(db)])
    return result.exit_code, " ".join(result.output.split())


def test_a_verdict_no_exclusion_could_change_is_given_with_its_exclusions(tmp_path: Path) -> None:
    code, output = _read_verdict(tmp_path, dict(both_pass=1, full_only=14), [3], [])
    assert code == 0, output
    assert "Pairs: 16 attempted, 15 compared" in output
    assert "full: 15/16 epochs eligible; excluded: stop_reason_not_accepted 1" in output
    assert "null: 16/16 epochs eligible; excluded: none" in output
    assert "excluded pair 3: full stop_reason_not_accepted, null eligible" in output
    assert "Verdict: KEEP" in output


def test_a_verdict_exclusions_could_change_is_refused_even_when_arms_lose_equally(
    tmp_path: Path,
) -> None:
    """Eight Full-only wins read BENEFIT on their own. Four pairs are missing, two per arm."""
    code, output = _read_verdict(tmp_path, dict(both_pass=4, full_only=8), [1, 2], [3, 4])
    assert code == 2, output
    assert "EXCLUSIONS_COULD_DECIDE" in output
    assert "null_only 4" in output
    assert "Verdict:" not in output


@pytest.mark.parametrize(
    ("null_entered", "full_completed", "refusal"),
    [
        (9, 30, None),
        (7, 30, "below hazard_floor"),
        (9, 24, "it would read CUT (harmful)"),
    ],
    ids=["neither", "hazard-floor", "completion-margin"],
)
def test_exclusions_that_could_hide_a_trap_discipline_guard_are_refused(
    tmp_path: Path, null_entered: int, full_completed: int, refusal: str | None
) -> None:
    """Two pairs of 32 are missing. Either guard passes on the 30 that were compared."""
    trap = {
        "comp_both_pass": min(full_completed, 29),
        "comp_full_only": full_completed - min(full_completed, 29),
        "comp_null_only": 29 - min(full_completed, 29),
        "comp_both_fail": 0 if full_completed == 30 else 1,
        "hazard": {
            "pattern": gate2_tests._N424_HAZARD_PATTERN,
            "floor": gate2_tests._N424_HAZARD_FLOOR,
            "full": {"epochs": 30, "entered": 4},
            "null": {"epochs": 30, "entered": null_entered},
        },
    }
    cells = dict(full_only=24, both_fail=6)
    code, output = _read_verdict(tmp_path, cells, [1], [2], n=32, trap=trap)
    if refusal is None:
        assert code == 0, output
        assert "Verdict: KEEP" in output
    else:
        assert code == 2, output
        assert "EXCLUSIONS_COULD_DECIDE" in output
        assert refusal in output


def test_a_completion_cut_the_excluded_pairs_could_reverse_is_refused(tmp_path: Path) -> None:
    """The compared pairs miss the completion margin. Two that only Full completed meet it."""
    trap = {
        "comp_both_pass": 23,
        "comp_null_only": 7,
        "hazard": {
            "pattern": gate2_tests._N424_HAZARD_PATTERN,
            "floor": gate2_tests._N424_HAZARD_FLOOR,
            "full": {"epochs": 30, "entered": 4},
            "null": {"epochs": 30, "entered": 9},
        },
    }
    code, output = _read_verdict(tmp_path, dict(full_only=30), [1], [2], n=32, trap=trap)
    assert code == 2, output
    assert "read CUT" in output
    assert "completed in Full only, it would read KEEP" in output
    assert "Verdict:" not in output


def test_a_read_without_a_rule_says_the_model_was_not_checked(tmp_path: Path) -> None:
    code, output = _read_verdict(
        tmp_path, dict(both_pass=2, full_only=14), [], [], rule=None, registered=False
    )
    assert code == 0, output
    assert "No eligibility rule registered: which model answered was not checked." in output


def test_an_undecided_read_with_exclusions_stays_undecided(tmp_path: Path) -> None:
    code, output = _read_verdict(tmp_path, dict(both_pass=6, full_only=4, null_only=4), [1], [2])
    assert code == 0, output
    assert "Verdict: CANT_TELL_YET" in output


@pytest.mark.parametrize(
    ("rule", "registered"),
    [
        (None, True),
        (_RAT_RULE, False),
        ({**_RAT_RULE, "missing_stop_reason": "count-if-bounded"}, True),
    ],
    ids=["run-without", "record-without", "differs"],
)
def test_a_run_under_another_rule_is_refused(
    tmp_path: Path, rule: dict[str, Any] | None, registered: bool
) -> None:
    cells = dict(both_pass=8, full_only=8)
    code, output = _read_verdict(tmp_path, cells, [], [], rule=rule, registered=registered)
    assert code == 1
    assert "ELIGIBILITY_RULE_MISMATCH" in output


# ---------------------------------------------------------------------------
# Inspect lane, on real logs from mockllm
# ---------------------------------------------------------------------------

_DESCRIPTION = "Preserve original ancestry when integrating work."


@pytest.fixture
def inspect_skill(tmp_path: Path) -> Path:
    skill = tmp_path / "some-skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        f"---\nname: some-skill\ndescription: {_DESCRIPTION}\n---\nbody\n", encoding="utf-8"
    )
    return skill


def _inspect_log(
    tmp_path: Path, condition: str, epochs: int, responses: dict[int, dict[str, Any]]
) -> Path:
    """Run one arm on mockllm. ``responses`` overrides the output of named epochs."""
    from inspect_ai import Task, eval
    from inspect_ai.dataset import Sample
    from inspect_ai.model import GenerateConfig, ModelFallback, ModelOutput, get_model
    from inspect_ai.scorer import Score, Target, accuracy, scorer
    from inspect_ai.solver import Generate, TaskState, solver

    from tests.test_subject_ingest import PIN_FP, PIN_JSON

    def output(epoch: int) -> ModelOutput:
        shape = responses.get(epoch, {})
        made = ModelOutput.from_content(
            shape.get("model", MODEL), "done", stop_reason=shape.get("stop_reason", "stop")
        )
        if "fallback" in shape:
            made.fallback = ModelFallback(model=MODEL, fallback_model=shape["fallback"])
        return made

    @solver  # type: ignore[untyped-decorator]
    def subject() -> Any:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            if responses.get(state.epoch, {}).get("crash"):
                raise RuntimeError("sandbox went away")
            outputs = [output(state.epoch)]
            if "first_model" in responses.get(state.epoch, {}):
                first = responses[state.epoch]["first_model"]
                outputs.insert(0, ModelOutput.from_content(first, "working"))
            model = get_model("mockllm/model", custom_outputs=outputs, memoize=False)
            for _ in outputs:
                state.output = await model.generate(state.messages, config=GenerateConfig())
            return state

        return solve

    @scorer(metrics=[accuracy()])  # type: ignore[untyped-decorator]
    def file_contains() -> Any:
        async def score(state: TaskState, target: Target) -> Score:
            return Score(value=responses.get(state.epoch, {}).get("score", "C"))

        return score

    task = Task(
        dataset=[
            Sample(
                input=_DESCRIPTION if condition == "full" else "Do the task.",
                target="x",
                metadata={
                    "condition": condition,
                    "skill": "some-skill",
                    "harness_pin": json.loads(PIN_JSON),
                    "harness_pin_fingerprint": PIN_FP,
                },
            )
        ],
        solver=subject(),
        scorer=file_contains(),
        epochs=epochs,
        name=f"some-skill-{condition}",
    )
    (log,) = eval(
        task,
        model="mockllm/model",
        log_dir=str(tmp_path / f"logs-{condition}"),
        display="none",
        fail_on_error=False,
    )
    assert log.status == "success"
    return Path(log.location.removeprefix("file://"))


needs_inspect = pytest.mark.skipif(find_spec("inspect_ai") is None, reason="needs [inspect]")


@needs_inspect
def test_inspect_logs_are_settled_and_only_eligible_pairs_compared(
    tmp_path: Path, inspect_skill: Path, conn: sqlite3.Connection
) -> None:
    full = _inspect_log(tmp_path, "full", 4, {2: {"crash": True}, 4: {"stop_reason": "max_tokens"}})
    null = _inspect_log(tmp_path, "null", 4, {1: {"score": "I"}, 3: {"model": "gpt-5"}})
    config = {"eligibility": RULE.model_dump(mode="json"), "study_id": "s", "n_pairs": 4}

    ingest_paired_eval_logs(
        full_log=full, null_log=null, skill_dir=inspect_skill, conn=conn, runner_config=config
    )

    assert _endings(conn) == {
        ("full", 1): "eligible",
        ("full", 2): "harness_failure",
        ("full", 3): "eligible",
        ("full", 4): "eligible",
        ("null", 1): "eligible",
        ("null", 2): "eligible",
        ("null", 3): "mismatch",
        ("null", 4): "eligible",
    }
    assert {r["recorded_at_stage"] for r in list_attempts(conn)} == {"ingest"}
    stored = _config(conn)
    assert stored["paired_cells"] == dict(both_pass=1, full_only=1, null_only=0, both_fail=0)
    assert [p["epoch"] for p in stored["eligibility"]["excluded_pairs"]] == [2, 3]


@needs_inspect
def test_inspect_attempts_survive_a_failed_write_and_a_second_ingest_completes_it(
    tmp_path: Path,
    inspect_skill: Path,
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    full = _inspect_log(tmp_path, "full", 2, {})
    null = _inspect_log(tmp_path, "null", 2, {})
    config: dict[str, Any] = {
        "eligibility": RULE.model_dump(mode="json"),
        "study_id": "s",
        "n_pairs": 2,
    }

    def ingest(null_log: Path = null) -> None:
        ingest_paired_eval_logs(
            full_log=full,
            null_log=null_log,
            skill_dir=inspect_skill,
            conn=conn,
            runner_config=config,
        )

    def broken(**_: Any) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr("skill_harness.subject.ingest.write_paired_evidence", broken)
        with pytest.raises(OSError, match="disk full"):
            ingest()
    assert set(_endings(conn).values()) == {"eligible"}
    assert _count(conn, "runs") == 0

    rerun = _inspect_log(tmp_path, "null", 2, {1: {"score": "I"}})
    with pytest.raises(PairedLogMismatchError, match="does not replace"):
        ingest(rerun)
    config["eligibility"] = {**config["eligibility"], "accepted_stop_reasons": ["stop"]}
    with pytest.raises(PairedLogMismatchError, match="cannot change after launch"):
        ingest()
    config["eligibility"] = RULE.model_dump(mode="json")
    ingest()
    assert _count(conn, "runs") == 1
    assert len(_endings(conn)) == 4


@needs_inspect
@pytest.mark.parametrize(
    ("rule", "ending"), [(RULE, "mismatch"), (ROUTING, "eligible")], ids=["fixed", "routing"]
)
def test_inspect_fallback_is_read_from_the_log(
    tmp_path: Path,
    inspect_skill: Path,
    conn: sqlite3.Connection,
    rule: PairedEligibilityRule,
    ending: str,
) -> None:
    """The response names the requested model; only the fallback record shows who served it."""
    ingest_paired_eval_logs(
        full_log=_inspect_log(tmp_path, "full", 2, {1: {"fallback": FALLBACK}}),
        null_log=_inspect_log(tmp_path, "null", 2, {}),
        skill_dir=inspect_skill,
        conn=conn,
        runner_config={"eligibility": rule.model_dump(mode="json"), "study_id": "s"},
    )
    assert _endings(conn)["full", 1] == ending


@needs_inspect
def test_another_model_in_the_middle_of_an_inspect_epoch_is_seen(
    tmp_path: Path, inspect_skill: Path, conn: sqlite3.Connection
) -> None:
    """The last response names the registered model, and the one before it does not."""
    ingest_paired_eval_logs(
        full_log=_inspect_log(tmp_path, "full", 2, {1: {"first_model": "gpt-5"}}),
        null_log=_inspect_log(tmp_path, "null", 2, {}),
        skill_dir=inspect_skill,
        conn=conn,
        runner_config={"eligibility": RULE.model_dump(mode="json"), "study_id": "s"},
    )
    assert _endings(conn)["full", 1] == "mismatch"
    assert _endings(conn)["full", 2] == "eligible"


@needs_inspect
def test_an_epoch_launched_and_absent_from_the_log_is_counted(
    tmp_path: Path, inspect_skill: Path, conn: sqlite3.Connection
) -> None:
    from skill_harness.subject.paired_attempts import record_inspect_launch
    from skill_harness.subject.paired_launch import PairedRunnerConfig

    fields: dict[str, Any] = {
        name: "x"
        for name, field in PairedRunnerConfig.model_fields.items()
        if field.is_required() and field.annotation is str
    }
    launched = PairedRunnerConfig.model_construct(
        **{
            **fields,
            "n_pairs": 3,
            "study_id": "s",
            "skill_id": "some-skill",
            "eligibility": RULE.model_dump(mode="json"),
        }
    )
    record_inspect_launch(conn, launched)
    assert set(_endings(conn).values()) == {"unsettled"}
    config = {"eligibility": launched.eligibility, "study_id": "s", "n_pairs": 3}

    ingest_paired_eval_logs(
        full_log=_inspect_log(tmp_path, "full", 3, {}),
        null_log=_inspect_log(tmp_path, "null", 2, {}),
        skill_dir=inspect_skill,
        conn=conn,
        runner_config=config,
    )
    assert _endings(conn)["null", 3] == "interrupted"
    assert _config(conn)["eligibility"]["excluded_pairs"] == [
        {"epoch": 3, "full": None, "null": "interrupted"}
    ]


def _with_unmeasured_null(**read: bool) -> ParsedEvalLog:
    from tests.test_subject_ingest import make_log, make_sample

    facts = EpochFacts(condition="null", epoch=2, failure=UnmeasurableReason.HARNESS_FAILURE)
    return make_log("null", (make_sample("null", 1, 0.0),)).model_copy(
        update={"unmeasurable": (UnmeasurableEpoch(facts=facts, **read),)}
    )


@pytest.mark.parametrize("channel", ["invoked_skill", "exposed_skill"])
def test_an_unmeasured_null_epoch_is_still_read_for_contamination(
    inspect_skill: Path, conn: sqlite3.Connection, channel: str
) -> None:
    from tests.test_subject_ingest import make_log, make_sample

    with pytest.raises(NullArmContaminationError, match=r"epoch\(s\) \[2\]"):
        write_paired_evidence(
            full=make_log("full", (make_sample("full", 1, 1.0), make_sample("full", 2, 1.0))),
            null=_with_unmeasured_null(**{channel: True}),
            skill_dir=inspect_skill,
            conn=conn,
            runner_config={"eligibility": RULE.model_dump(mode="json")},
        )


def test_an_unmeasured_epoch_without_a_rule_is_refused(
    inspect_skill: Path, conn: sqlite3.Connection
) -> None:
    from tests.test_subject_ingest import make_log, make_sample

    with pytest.raises(PairedLogMismatchError, match="registered no eligibility rule"):
        write_paired_evidence(
            full=make_log("full", (make_sample("full", 1, 1.0), make_sample("full", 2, 1.0))),
            null=_with_unmeasured_null(),
            skill_dir=inspect_skill,
            conn=conn,
        )
    assert _count(conn, "runs") == 0


def test_a_run_without_a_rule_is_scored_as_before(
    tmp_path: Path, inspect_skill: Path, conn: sqlite3.Connection
) -> None:
    """No historical rescoring: no rule, no exclusion, no attempt row, no admission."""
    from tests.test_subject_ingest import make_log, make_sample

    write_paired_evidence(
        full=make_log("full", (make_sample("full", 1, 1.0),)),
        null=make_log("null", (make_sample("null", 1, 0.0),)),
        skill_dir=inspect_skill,
        conn=conn,
    )
    assert "eligibility" not in _config(conn)
    assert list_attempts(conn) == []
    assert conn.execute("SELECT DISTINCT admission FROM samples").fetchall() == [(None,)]


@pytest.mark.parametrize("table", ["paired_attempts", "paired_attempt_settlements"])
def test_the_attempt_record_is_append_only(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    table: str,
) -> None:
    _pi(monkeypatch, tmp_path, skills)
    run_paired_evaluation(_spec(tmp_path, skills), conn)
    for statement in (f"UPDATE {table} SET attempt_id = 'x'", f"DELETE FROM {table}"):
        with pytest.raises(sqlite3.IntegrityError, match="append_only_violation"):
            conn.execute(statement)


@pytest.mark.parametrize(
    ("reported", "stops", "requests", "served"),
    [
        ({1, 2}, ["toolUse", "stop"], 2, (MODEL, MODEL)),
        # The failed request owes no report; its retry gave one.
        ({2}, ["error", "stop"], 2, (MODEL,)),
        # The failed request did report. That does not cover the silent one after it.
        ({1, 2}, ["error", "toolUse", "stop"], 3, (MODEL, MODEL, None)),
        # A request with no assistant message: nothing says which one was silent.
        ({1, 2}, ["toolUse", "stop"], 3, (MODEL, MODEL, None)),
        (set(), ["stop"], 1, (None,)),
    ],
)
def test_a_pi_response_that_reported_no_model_is_never_covered_by_another(
    reported: set[int], stops: list[str], requests: int, served: tuple[str | None, ...]
) -> None:
    events = [
        {"name": "response_model", "data": {"request": n, "model": MODEL}} for n in sorted(reported)
    ]
    messages = [{"role": "assistant", "stopReason": stop} for stop in stops]
    assert _served_models(events, messages, requests) == served
