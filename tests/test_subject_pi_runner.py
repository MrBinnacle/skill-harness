"""Production-path tests for the Pi paired driver (subject/pi/runner.py).

These differ from ``test_subject_pi.py`` in the property they establish.
That file calls each adapter function directly and proves the function
behaves. This file drives the real entry point, ``run_paired_evaluation``,
and proves the CONTROLS FIRE ON THE PATH -- the gap that made a set of
passing unit tests coexist with two pre-spend controls that no production
caller invoked.

So every test here starts at the driver and asserts on what reached the OS
boundary. A test that called ``verify_parser_identity`` itself would prove
nothing about wiring, which is the whole point.

The Pi executable is substituted, not mocked away: ``FakePi`` replaces
``subprocess.run`` for the launcher module and records every argv it
receives. That records three distinguishable command kinds -- the version
probe, an epoch launch, and the oracle -- so a test can assert that an
epoch launch NEVER HAPPENED while the (free) version probe did. No model is
called and nothing is spent at any point.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from skill_harness.cli.main import cli
from skill_harness.storage.migrations import open_evidence
from skill_harness.subject.ingest import (
    _INVARIANT_SCORER,
    ORACLE_METRIC_VERSION,
    NoEligiblePairsError,
    NullArmContaminationError,
)
from skill_harness.subject.paired_eligibility import PairedEligibilityRule
from skill_harness.subject.pi.launcher import ContainerSpec, ParserIdentityMismatchError
from skill_harness.subject.pi.parser import MidEpochIdentityChangeError, parser_identity
from skill_harness.subject.pi.roster import PiRosterError
from skill_harness.subject.pi.runner import (
    EpochExecutionError,
    PairedRunSpec,
    RecoveryError,
    RuntimeVersionMismatchError,
    SecretInEvidenceError,
    SkillChangedDuringRunError,
    recover_paired_evaluation,
    run_paired_evaluation,
    validate_pre_spend,
)
from tests.test_subject_pi import (
    MODEL,
    PROVIDER,
    SKILL_MD,
    THINKING,
    make_epoch_dir,
)

RUNTIME_VERSION = "0.85.1"


RULE = PairedEligibilityRule(
    comparison="fixed-model",
    served_model=MODEL,
    accepted_stop_reasons=("stop", "max_tokens"),
)


class FakePi:
    """A substituted Pi binary that records what it was asked to run.

    Three command kinds are told apart by argv, which is how a test can
    prove an epoch never launched:

    * ``--version``  -- the free runtime probe, part of the pre-spend gate;
    * ``bash -lc``   -- the oracle, run after the epoch;
    * anything else  -- AN EPOCH LAUNCH, i.e. the spend boundary.

    On an epoch launch it materialises the capture artifacts the real Pi
    capture extension would have written, using the same synthetic builders
    the seam tests use, so the parse layer downstream is exercised for real.
    """

    def __init__(
        self,
        *,
        root: Path,
        skill_dir: Path,
        treatment_name: str,
        roster_names: list[str],
        roster_paths: dict[str, Path],
        null_exposed: bool = False,
        full_invoked: bool = True,
        model_changes: int = 1,
        returncode: int = 0,
        failed_condition: str | None = None,
        terminal_failure: str | None = None,
        omit_agent_end: bool = False,
        oracle_timeout: bool = False,
        container_prefix: tuple[str, ...] = (),
        container_version: str = RUNTIME_VERSION,
        host_version: str = RUNTIME_VERSION,
    ) -> None:
        self.container_prefix = container_prefix
        self.container_version = container_version
        self.host_version = host_version
        self.root = root
        self.skill_dir = skill_dir
        self.treatment_name = treatment_name
        self.roster_names = roster_names
        self.roster_paths = roster_paths
        self.null_exposed = null_exposed
        self.full_invoked = full_invoked
        self.model_changes = model_changes
        self.returncode = returncode
        self.failed_condition = failed_condition
        self.terminal_failure = terminal_failure
        self.omit_agent_end = omit_agent_end
        self.oracle_timeout = oracle_timeout
        self.version_probes: list[list[str]] = []
        self.epoch_launches: list[list[str]] = []
        self.oracle_calls: list[list[str]] = []

    @property
    def spent(self) -> bool:
        """True once a provider-facing epoch has been launched."""
        return bool(self.epoch_launches)

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "--version" in argv:
            self.version_probes.append(list(argv))
            # The two boundaries report DIFFERENT versions, which is what
            # makes the provenance defect observable: a probe that skips the
            # container prefix measures the host copy.
            through_container = bool(self.container_prefix) and (
                tuple(argv[: len(self.container_prefix)]) == self.container_prefix
            )
            version = self.container_version if through_container else self.host_version
            return subprocess.CompletedProcess(argv, 0, version + "\n", "")
        # The oracle is also wrapped in the container prefix, so match on the
        # bash invocation wherever it sits rather than at argv[0].
        rest = list(argv[len(self.container_prefix) :]) if self.container_prefix else list(argv)
        if rest[:2] == ["bash", "-lc"]:
            self.oracle_calls.append(list(argv))
            if self.oracle_timeout:
                raise subprocess.TimeoutExpired(cmd=argv, timeout=kwargs.get("timeout", 0))
            return subprocess.CompletedProcess(argv, 0, "", "")

        self.epoch_launches.append(list(argv))
        condition = "full" if str(self.skill_dir) in " ".join(argv) else "null"
        env = kwargs.get("env") or {}
        capture_dir = Path(env["PI_CAPTURE_DIR"])
        name = capture_dir.name
        built = make_epoch_dir(
            capture_dir.parent,
            name,
            exposed=(condition == "full") or self.null_exposed,
            invoked=(condition == "full") and self.full_invoked,
            skill_dir=self.skill_dir,
            model_changes=self.model_changes,
            stop=(
                condition != self.failed_condition
                or self.terminal_failure is not None
                or self.omit_agent_end
            ),
            roster=(
                self.roster_names
                if condition == "full"
                else [n for n in self.roster_names if n != self.treatment_name]
            ),
        )
        assert built == capture_dir
        if condition == self.failed_condition and self.terminal_failure is not None:
            start = json.loads((capture_dir / "session_start.json").read_text(encoding="utf-8"))
            session_path = Path(start["sessionFile"])
            lines = session_path.read_text(encoding="utf-8").splitlines()
            prior_stop = json.loads(lines[-1])
            assert prior_stop["message"]["stopReason"] == "stop"
            terminal = {
                **prior_stop,
                "id": "a10",
                "parentId": prior_stop["id"],
                "message": {**prior_stop["message"], "stopReason": self.terminal_failure},
            }
            lines.append(json.dumps(terminal))
            session_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        if condition == self.failed_condition and self.omit_agent_end:
            events_path = capture_dir / "events.jsonl"
            lines = events_path.read_text(encoding="utf-8").splitlines()
            lines = [line for line in lines if json.loads(line).get("name") != "agent_end"]
            events_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        # The synthetic builder writes each roster member's filePath under
        # its own root. The real runtime reports the actual skill
        # directories, and the parser's roster attestation compares against
        # them, so point them at the real dirs here rather than relaxing the
        # attestation to accept either.
        agent_start_path = capture_dir / "agent_start.json"
        agent_start = json.loads(agent_start_path.read_text(encoding="utf-8"))
        for entry in agent_start["systemPromptOptions"]["skills"]:
            entry["filePath"] = str(self.roster_paths[entry["name"]] / "SKILL.md")
        agent_start_path.write_text(json.dumps(agent_start), encoding="utf-8")

        return subprocess.CompletedProcess(argv, self.returncode, "", "")


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = open_evidence(tmp_path / "evidence.db")
    yield connection
    connection.close()


@pytest.fixture
def skills(tmp_path: Path) -> tuple[Path, Path]:
    """The treatment and one baseline member, laid out as the roster needs."""
    treatment = tmp_path / "rebase-trap"
    treatment.mkdir()
    (treatment / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")
    baseline = tmp_path / "baseline-skill"
    baseline.mkdir()
    (baseline / "SKILL.md").write_text(
        "---\nname: baseline-skill\ndescription: A baseline member.\n---\nbody\n",
        encoding="utf-8",
    )
    return treatment, baseline


def _spec(
    tmp_path: Path,
    skills: tuple[Path, Path],
    *,
    baseline_dirs: tuple[Path, ...] | None = None,
    declared_parser_identity: dict[str, str] | None = None,
    n_pairs: int = 1,
    container: ContainerSpec | None = None,
    expected_runtime_version: str | None = RUNTIME_VERSION,
    oracle_command: str = "true",
    oracle_timeout_s: int = 600,
) -> PairedRunSpec:
    treatment, baseline = skills
    template = tmp_path / "template"
    template.mkdir(exist_ok=True)
    (template / "task.txt").write_text("do the task\n", encoding="utf-8")
    return PairedRunSpec(
        pi_bin="pi",
        provider=PROVIDER,
        model=MODEL,
        thinking_level=THINKING,
        tool_allowlist=("read", "bash"),
        baseline_dirs=baseline_dirs if baseline_dirs is not None else (baseline,),
        treatment_dir=treatment,
        skill_name="rebase-trap",
        prompt="Do the task.",
        oracle_command=oracle_command,
        oracle_timeout_s=oracle_timeout_s,
        workspace_template=template,
        workspace=tmp_path / "ws",
        artifact_root=tmp_path / "artifacts",
        n_pairs=n_pairs,
        declared_env={"PATH": "/usr/bin"},
        secret_env={},
        container=container,
        expected_runtime_version=expected_runtime_version,
        declared_parser_identity=declared_parser_identity,
        route="openrouter",
        eligibility=RULE,
    )


def _config_json(spec: PairedRunSpec) -> str:
    assert spec.eligibility is not None
    config = {**asdict(spec), "eligibility": spec.eligibility.model_dump(mode="json")}
    return json.dumps(config, default=str)


def _install(monkeypatch: pytest.MonkeyPatch, fake: FakePi) -> None:
    monkeypatch.setattr("skill_harness.subject.pi.launcher.subprocess.run", fake)


def _fake_for(tmp_path: Path, skills: tuple[Path, Path], **kwargs: Any) -> FakePi:
    treatment, baseline = skills
    return FakePi(
        root=tmp_path,
        skill_dir=treatment,
        treatment_name="rebase-trap",
        roster_names=["baseline-skill", "rebase-trap"],
        roster_paths={"baseline-skill": baseline, "rebase-trap": treatment},
        **kwargs,
    )


# ---------------------------------------------------------------------------
# A -- parser identity blocks spend
# ---------------------------------------------------------------------------


def test_parser_identity_mismatch_blocks_spend(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A declared identity that is not the live one refuses before launch.

    The assertion that matters is ``not fake.spent``: the refusal is worth
    nothing if it fires after the money is gone.
    """
    fake = _fake_for(tmp_path, skills)
    _install(monkeypatch, fake)
    declared = dict(parser_identity())
    declared["content_hash"] = "0" * 64

    spec = _spec(tmp_path, skills, declared_parser_identity=declared)
    with pytest.raises(ParserIdentityMismatchError):
        run_paired_evaluation(spec, conn)

    assert not fake.spent, "an epoch was launched despite the identity refusal"
    assert fake.epoch_launches == []
    assert fake.oracle_calls == []
    assert fake.version_probes == [], (
        "identity is checked before the runtime probe, so nothing should have run at all"
    )
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# B -- roster refusal blocks spend
# ---------------------------------------------------------------------------


def test_roster_refusal_blocks_spend(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An invalid roster refuses before launch.

    The case used is a baseline member whose name collides with the
    treatment, which Pi would resolve first-wins so that the mounted
    treatment is not the one tested.

    On cross-arm symmetry specifically, note what this test can and cannot
    establish. The driver builds both rosters from one baseline tuple, so
    Full = Null + treatment holds by construction and
    ``verify_pair_symmetry`` cannot fail on this path. It is called anyway
    (``validate_pre_spend``), as a standing assertion against a future
    caller that assembles the two arms separately. Its discriminating
    coverage remains the direct unit test and mutant M-P1; this test proves
    the roster gate as a whole precedes spend.
    """
    treatment, _baseline = skills
    collider = tmp_path / "collider"
    collider.mkdir()
    (collider / "SKILL.md").write_text(
        "---\nname: rebase-trap\ndescription: A colliding baseline.\n---\nbody\n",
        encoding="utf-8",
    )
    fake = _fake_for(tmp_path, skills)
    _install(monkeypatch, fake)

    spec = _spec(tmp_path, skills, baseline_dirs=(collider,))
    with pytest.raises(PiRosterError):
        run_paired_evaluation(spec, conn)

    assert not fake.spent, "an epoch was launched despite the roster refusal"
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    assert treatment.is_dir()


# ---------------------------------------------------------------------------
# C -- the valid path reaches the existing write path
# ---------------------------------------------------------------------------


def test_valid_pair_runs_and_reaches_ingest(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """entry -> validations -> launch -> capture -> parse -> ingest.

    Asserts the handoff actually occurred by reading the evidence store,
    not by trusting the returned object.
    """
    fake = _fake_for(tmp_path, skills)
    _install(monkeypatch, fake)

    result = run_paired_evaluation(_spec(tmp_path, skills), conn)

    assert len(fake.epoch_launches) == 2, "one Full and one Null epoch"
    assert len(fake.oracle_calls) == 2
    assert len(fake.version_probes) == 5, "before spend, then before and after each launch (#770)"

    rows = conn.execute("SELECT run_id, run_kind, config_json FROM runs").fetchall()
    assert len(rows) == 1
    assert rows[0][1] == "evaluate_skill"
    assert rows[0][0] == result.run_id
    config = json.loads(rows[0][2])
    assert config["runner"]["runtime"]["name"] == "pi", (
        "the runtime discriminator must survive into the stored config"
    )
    assert config["runner"]["parser"]["version"] == parser_identity()["version"]

    samples = conn.execute(
        "SELECT condition, harness_pin_fingerprint FROM samples ORDER BY condition"
    ).fetchall()
    assert {r[0] for r in samples} == {"full", "null"}
    assert len({r[1] for r in samples}) == 1, (
        "both arms must share one pin fingerprint or every verdict writes inadmissible"
    )


# ---------------------------------------------------------------------------
# D -- exposed Full / uninvoked Full is admissible (the #384 shape)
# ---------------------------------------------------------------------------


def test_exposed_but_uninvoked_full_is_accepted(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Zero invocation with full exposure is accepted, through the driver.

    Treatment is exposure, not invocation. This is the historically
    important case: the pair must be written, not refused.
    """
    fake = _fake_for(tmp_path, skills, full_invoked=False)
    _install(monkeypatch, fake)

    result = run_paired_evaluation(_spec(tmp_path, skills), conn)

    # Exposure and invocation are summarised on the result and in the run's
    # config, not as sample columns.
    assert result.exposure.exposed_count == 1, "the Full arm was exposed"
    assert result.pi_c.invocations == 0, "and invoked the skill zero times"
    assert result.pi_c.trials == 1
    assert result.admissibility_state == "admissible", (
        "zero invocation under full exposure is ADMISSIBLE: treatment is exposure, not invocation"
    )
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1


# ---------------------------------------------------------------------------
# E -- Null contamination is reached through the driver
# ---------------------------------------------------------------------------


def test_null_contamination_refuses_through_the_driver(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An exposed Null arm reaches the EXISTING scientific refusal.

    The driver does not re-implement this; it must simply not swallow it.
    """
    fake = _fake_for(tmp_path, skills, null_exposed=True)
    _install(monkeypatch, fake)

    with pytest.raises(NullArmContaminationError):
        run_paired_evaluation(_spec(tmp_path, skills), conn)

    assert fake.spent, "this refusal is post-spend by nature: the epochs ran"
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0, (
        "a contaminated pair must leave no run behind"
    )


# ---------------------------------------------------------------------------
# F -- a mid-epoch identity change is refused before ingest
# ---------------------------------------------------------------------------


def test_mid_epoch_identity_change_refuses_before_ingest(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second model_change entry refuses at parse, before evidence exists."""
    fake = _fake_for(tmp_path, skills, model_changes=2)
    _install(monkeypatch, fake)

    with pytest.raises(MidEpochIdentityChangeError):
        run_paired_evaluation(_spec(tmp_path, skills), conn)

    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# Fail-closed on a nonzero epoch
# ---------------------------------------------------------------------------


def test_nonzero_epoch_refuses_before_evidence(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An epoch that did not complete is apparatus failure, not an outcome."""
    from skill_harness.subject.pi.runner import EpochExecutionError

    fake = _fake_for(tmp_path, skills, returncode=1)
    _install(monkeypatch, fake)

    with pytest.raises(EpochExecutionError):
        run_paired_evaluation(_spec(tmp_path, skills), conn)

    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0


@pytest.mark.parametrize("condition", ["full", "null"])
def test_pi_runtime_error_with_zero_exit_refuses_before_evidence(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    condition: str,
) -> None:
    """The paired driver must honor the capture status even when Pi exits zero."""
    fake = _fake_for(tmp_path, skills, failed_condition=condition)
    _install(monkeypatch, fake)

    with pytest.raises(NoEligiblePairsError, match=rf"{condition} stop_reason_not_accepted"):
        run_paired_evaluation(_spec(tmp_path, skills), conn)

    assert len(fake.epoch_launches) == 2
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM oracle_verdicts").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0] == 0


@pytest.mark.parametrize("condition", ["full", "null"])
@pytest.mark.parametrize("terminal_failure", ["error", "aborted"])
def test_pi_earlier_stop_does_not_admit_terminal_failure(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    condition: str,
    terminal_failure: str,
) -> None:
    fake = _fake_for(
        tmp_path, skills, failed_condition=condition, terminal_failure=terminal_failure
    )
    _install(monkeypatch, fake)

    with pytest.raises(NoEligiblePairsError, match=rf"{condition} stop_reason_not_accepted"):
        run_paired_evaluation(_spec(tmp_path, skills), conn)

    assert len(fake.epoch_launches) == 2
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM oracle_verdicts").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0] == 0


def test_oracle_timeout_refuses_before_evidence(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An oracle that outlives its timeout is apparatus failure, not a 0.0.

    The oracle runs after spend, so the refusal cannot prevent cost; it must
    still refuse before any evidence is assembled, with a typed error rather
    than the raw ``subprocess.TimeoutExpired``.
    """
    from skill_harness.subject.pi.runner import EpochExecutionError

    fake = _fake_for(tmp_path, skills, oracle_timeout=True)
    _install(monkeypatch, fake)

    with pytest.raises(EpochExecutionError, match=r"full epoch 0: oracle_failed"):
        run_paired_evaluation(
            _spec(
                tmp_path,
                skills,
                oracle_command="sleep 60",
                oracle_timeout_s=1,
            ),
            conn,
        )

    assert len(fake.epoch_launches) == 2
    assert len(fake.oracle_calls) == 2
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM oracle_verdicts").fetchone()[0] == 0


def test_pi_missing_agent_end_refuses_before_evidence(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _fake_for(tmp_path, skills, failed_condition="full", omit_agent_end=True)
    _install(monkeypatch, fake)

    with pytest.raises(NoEligiblePairsError, match=r"full no_termination_boundary"):
        run_paired_evaluation(_spec(tmp_path, skills), conn)

    assert len(fake.epoch_launches) == 2
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM oracle_verdicts").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# The dry-run gate spends nothing
# ---------------------------------------------------------------------------


CONTAINER = ContainerSpec(
    argv_prefix=("docker", "run", "--rm", "--network", "none", "img@sha256:abc"),
    image_digest="img@sha256:abc",
    network_policy="none",
)


def test_runtime_version_is_measured_across_the_container_boundary(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pinned version comes from the binary that actually runs.

    The substituted Pi reports DIFFERENT versions on the two boundaries. The
    host copy is deliberately a version the run does not declare, so a probe
    that skips the container prefix measures something the pin must never
    carry.

    Without the fix the driver measured the host copy and pinned it, while
    the epoch executed the container's. Both values are real Pi versions, so
    nothing downstream could tell the pin was describing a process that
    never ran.
    """
    fake = _fake_for(
        tmp_path,
        skills,
        container_prefix=CONTAINER.argv_prefix,
        container_version=RUNTIME_VERSION,
        host_version="9.9.9-host-copy",
    )
    _install(monkeypatch, fake)

    result = run_paired_evaluation(_spec(tmp_path, skills, container=CONTAINER), conn)

    assert fake.version_probes, "the runtime must be measured"
    for probe in fake.version_probes:
        assert tuple(probe[: len(CONTAINER.argv_prefix)]) == CONTAINER.argv_prefix, (
            "the version probe must cross the same boundary as the epoch"
        )

    pin_json = conn.execute("SELECT harness_pin_json FROM samples LIMIT 1").fetchone()[0]
    pinned = json.loads(pin_json)
    assert pinned["runtime_version"] == RUNTIME_VERSION
    assert pinned["runtime_version"] != "9.9.9-host-copy", (
        "the pin recorded the host copy's version for a process that ran in a container"
    )
    assert pinned["image_digest"] == CONTAINER.image_digest
    assert result.admissibility_state == "admissible"


def test_container_version_mismatch_refuses_before_any_epoch(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """driver -> version check -> mismatch -> refusal -> no epoch launch.

    The container reports a version the run did not declare. The refusal
    must fire before the spend boundary, not after.
    """
    fake = _fake_for(
        tmp_path,
        skills,
        container_prefix=CONTAINER.argv_prefix,
        container_version="0.86.0-unpinned",
        host_version=RUNTIME_VERSION,
    )
    _install(monkeypatch, fake)

    spec = _spec(tmp_path, skills, container=CONTAINER)
    with pytest.raises(RuntimeVersionMismatchError):
        run_paired_evaluation(spec, conn)

    assert not fake.spent, "an epoch launched despite the runtime-version refusal"
    assert fake.epoch_launches == []
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0


def test_validate_pre_spend_launches_no_epoch(
    tmp_path: Path, skills: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate is reachable without spending, and reports what it checked."""
    fake = _fake_for(tmp_path, skills)
    _install(monkeypatch, fake)

    validated = validate_pre_spend(_spec(tmp_path, skills))

    assert not fake.spent
    assert validated.checks == (
        "eligibility_registered",
        "parser_identity",
        "runtime_version",
        "roster_full",
        "roster_null",
        "pair_symmetry",
        "pin_constructed",
    )
    assert validated.runtime_version == RUNTIME_VERSION
    assert [e.name for e in validated.full_roster] == ["baseline-skill", "rebase-trap"]
    assert [e.name for e in validated.null_roster] == ["baseline-skill"]
    assert validated.treatment.name == "rebase-trap"


@pytest.mark.parametrize("execute", [False, True], ids=["dry-run", "execute-after-drift"])
def test_cli_rechecks_the_runtime_at_execution(
    tmp_path: Path,
    skills: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    execute: bool,
) -> None:
    """The runtime changes after the dry-run report: execution must measure it again."""
    fake = _fake_for(tmp_path, skills)

    def runtime_changes(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        result = fake(argv, **kwargs)
        if "--version" in argv:
            fake.host_version = "changed-after-report"
        return result

    monkeypatch.setattr("skill_harness.subject.pi.launcher.subprocess.run", runtime_changes)
    config = tmp_path / "pi-config.json"
    config.write_text(_config_json(_spec(tmp_path, skills)), encoding="utf-8")
    evidence_db, runtime_db = tmp_path / "cli-evidence.db", tmp_path / "cli-runtime.db"
    args = ["run", "pi-paired", str(config)]
    args += ["--evidence-db", str(evidence_db), "--runtime-db", str(runtime_db)]
    result = CliRunner().invoke(cli, args + (["--execute"] if execute else []))

    assert "not scientific qualification or spend authorization" in result.output
    assert fake.epoch_launches == []
    assert fake.oracle_calls == []
    if not execute:
        assert result.exit_code == 0, result.output
        assert not evidence_db.exists()
        assert not runtime_db.exists()
    else:
        assert result.exit_code == 4, result.output
        assert "changed-after-report" in result.output
        connection = open_evidence(evidence_db)
        try:
            assert connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
            assert connection.execute("SELECT COUNT(*) FROM samples").fetchone()[0] == 0
        finally:
            connection.close()


@pytest.mark.parametrize(
    ("capture", "exit_code"),
    [
        ("malformed", 4),
        ("missing", 4),
        ("identity-change", 4),
        ("valid", 0),
        ("pre-spend", 3),
        ("split", 3),
    ],
)
def test_cli_pi_paired_capture_refusal(
    tmp_path: Path,
    skills: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capture: str,
    exit_code: int,
) -> None:
    fake = _fake_for(tmp_path, skills)
    private_detail = "synthetic-private-capture-detail"

    def run_fake(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        completed = fake(argv, **kwargs)
        env = kwargs.get("env", {})
        if "PI_CAPTURE_DIR" not in env:
            return completed
        agent_start = Path(env["PI_CAPTURE_DIR"]) / "agent_start.json"
        if capture == "malformed":
            agent_start.write_text("{not JSON", encoding="utf-8")
        elif capture == "missing":
            agent_start.unlink()
        elif capture == "identity-change":
            data = json.loads(agent_start.read_text(encoding="utf-8"))
            data["model"]["id"] = private_detail
            agent_start.write_text(json.dumps(data), encoding="utf-8")
        return completed

    monkeypatch.setattr("skill_harness.subject.pi.launcher.subprocess.run", run_fake)
    expected_version = "wrong-version" if capture == "pre-spend" else RUNTIME_VERSION
    spec = _spec(tmp_path, skills, expected_runtime_version=expected_version)
    if capture == "split":
        spec = replace(spec, scorer_name=_INVARIANT_SCORER)
    config = tmp_path / "pi-config.json"
    config.write_text(_config_json(spec), encoding="utf-8")
    evidence_db, runtime_db = tmp_path / "cli-evidence.db", tmp_path / "cli-runtime.db"
    result = CliRunner().invoke(
        cli,
        [
            "run",
            "pi-paired",
            str(config),
            "--execute",
            "--evidence-db",
            str(evidence_db),
            "--runtime-db",
            str(runtime_db),
        ],
    )

    assert result.exit_code == exit_code, result.exception
    assert "Traceback" not in result.output
    assert private_detail not in result.output
    if capture in ("pre-spend", "split"):
        assert "REFUSAL (pre-spend)" in result.output
        assert not fake.spent
        assert not evidence_db.exists()
        assert not runtime_db.exists()
        return

    assert fake.spent
    if capture == "valid":
        assert "Pair written." in result.output
    else:
        assert "REFUSAL (apparatus)" in result.output
        assert "No evidence was written for this pair." in result.output

    connection = open_evidence(evidence_db)
    try:
        valid = capture == "valid"
        assert connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == (1 if valid else 0)
        assert connection.execute("SELECT COUNT(*) FROM samples").fetchone()[0] == (
            2 if valid else 0
        )
    finally:
        connection.close()


def test_cli_refusal_prints_a_remedy_command_that_runs_as_pasted(
    tmp_path: Path,
    skills: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The printed audit-metric command, taken from the CLI's own output, must work.

    PR 977 review: Rich broke the command at the terminal width, so its first
    line ran alone against ./evidence.db, and an unquoted path with a space
    split the argument. The store here sits under a long folder name with a
    space and square brackets, on a narrow terminal, and the command is run
    from another folder.
    """
    import shlex

    fake = _fake_for(tmp_path, skills)
    monkeypatch.setattr("skill_harness.subject.pi.launcher.subprocess.run", fake)
    monkeypatch.setenv("COLUMNS", "80")
    spec = _spec(tmp_path, skills)
    config = tmp_path / "pi-config.json"
    config.write_text(_config_json(spec), encoding="utf-8")
    store_dir = tmp_path / "a store folder with spaces (x) [bold]" / ("long-name-" * 4)
    store_dir.mkdir(parents=True)
    evidence_db, runtime_db = store_dir / "evidence.db", store_dir / "runtime.db"
    metric_id = f"subject:{spec.scorer_name}"
    connection = open_evidence(evidence_db)
    try:
        connection.execute(
            "INSERT INTO metric_versions (metric_id, version, implementation_hash, tier, "
            "audited, mechanical_validity_test_passed, registered_at) "
            "VALUES (?, '0.5.2', ?, 1, 1, 1, '2026-12-01T00:00:00.000Z')",
            (metric_id, "b" * 64),
        )
        connection.commit()
    finally:
        connection.close()
    run_args = ["run", "pi-paired", str(config), "--execute"]
    run_args += ["--evidence-db", str(evidence_db), "--runtime-db", str(runtime_db)]

    refused = CliRunner().invoke(cli, run_args)

    assert refused.exit_code == 4, refused.output
    assert fake.epoch_launches == []
    commands = [
        line for line in refused.output.splitlines() if "skill-harness audit-metric" in line
    ]
    assert len(commands) == 1, refused.output
    argv = shlex.split(commands[0])
    assert argv[0] == "skill-harness"
    assert argv[-2:] == ["--evidence-db", str(evidence_db)], commands[0]

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    registered = CliRunner().invoke(cli, argv[1:])

    assert registered.exit_code == 0, registered.output
    assert list(elsewhere.iterdir()) == [], "the command wrote a store in the current folder"
    connection = open_evidence(evidence_db)
    try:
        rows = connection.execute(
            "SELECT version, audited FROM metric_versions WHERE metric_id = ? ORDER BY version",
            (metric_id,),
        ).fetchall()
    finally:
        connection.close()
    assert [tuple(r) for r in rows] == [("0.5.2", 1), (ORACLE_METRIC_VERSION, 1)]

    written = CliRunner().invoke(cli, run_args)

    assert written.exit_code == 0, written.output
    assert "Pair written." in written.output


# ---------------------------------------------------------------------------
# The apparatus must not change during a run (#770, #890), and a provider
# secret must not reach the append-only store (#891)
# ---------------------------------------------------------------------------

_SECRET = "synthetic-marker-not-a-key-0001"


def _evidence_rows(conn: sqlite3.Connection) -> int:
    return sum(
        int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        for table in ("runs", "samples", "oracle_verdicts")
    )


def _after_launch(fake: FakePi, number: int, action: Callable[[Path], None]) -> Any:
    """``fake``, running ``action(capture_dir)`` once its ``number``-th epoch has ended."""

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        before = len(fake.epoch_launches)
        done = fake(argv, **kwargs)
        if len(fake.epoch_launches) == number > before:
            action(Path(kwargs["env"]["PI_CAPTURE_DIR"]))
        return done

    return run


@pytest.mark.parametrize("declared", [RUNTIME_VERSION, None])
@pytest.mark.parametrize("launched", [1, 2, 4])
def test_a_runtime_that_changes_during_a_run_never_becomes_evidence(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    declared: str | None,
    launched: int,
) -> None:
    fake = _fake_for(tmp_path, skills)

    def upgrade(_: Path) -> None:
        fake.host_version = "9.9.9"

    monkeypatch.setattr(
        "skill_harness.subject.pi.launcher.subprocess.run", _after_launch(fake, launched, upgrade)
    )
    spec = _spec(tmp_path, skills, n_pairs=2, expected_runtime_version=declared)
    original = fake.host_version
    with pytest.raises(RuntimeVersionMismatchError, match=r"9\.9\.9"):
        run_paired_evaluation(spec, conn)
    assert len(fake.epoch_launches) == launched
    if launched == 4:
        fake.host_version = original
        with pytest.raises(RecoveryError, match="cannot become evidence"):
            recover_paired_evaluation(spec, conn)
    assert _evidence_rows(conn) == 0


@pytest.mark.parametrize("member", [0, 1], ids=["treatment", "baseline"])
@pytest.mark.parametrize("launched", [1, 2], ids=["mid-run", "last-epoch"])
def test_a_skill_edited_during_the_run_is_refused(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    member: int,
    launched: int,
) -> None:
    """The edit keeps the name, location and description, so only the hash can show it."""
    fake = _fake_for(tmp_path, skills)
    card = skills[member] / "SKILL.md"
    original = card.read_text(encoding="utf-8")

    def edit(_: Path) -> None:
        card.write_text(original + "\nan edited line\n", encoding="utf-8")

    monkeypatch.setattr(
        "skill_harness.subject.pi.launcher.subprocess.run", _after_launch(fake, launched, edit)
    )
    spec = _spec(tmp_path, skills)
    with pytest.raises(SkillChangedDuringRunError, match=skills[member].name):
        run_paired_evaluation(spec, conn)
    assert len(fake.epoch_launches) == launched
    assert _evidence_rows(conn) == 0

    # Putting the file back does not make the epoch evidence: the refusal is stored.
    card.write_text(original, encoding="utf-8")
    if launched == 2:
        with pytest.raises(RecoveryError, match="guard refused"):
            recover_paired_evaluation(spec, conn)
    assert _evidence_rows(conn) == 0


def _say(text: str) -> Callable[[Path], None]:
    """Make the epoch's final assistant message quote ``text``."""

    def rewrite(capture_dir: Path) -> None:
        start = json.loads((capture_dir / "session_start.json").read_text(encoding="utf-8"))
        session = Path(start["sessionFile"])
        lines = session.read_text(encoding="utf-8").splitlines()
        last = json.loads(lines[-1])
        last["message"]["content"] = [{"type": "text", "text": f"done {text} done"}]
        session.write_text("\n".join([*lines[:-1], json.dumps(last)]) + "\n", encoding="utf-8")

    return rewrite


@pytest.mark.parametrize("launched", [1, 2], ids=["full", "null"])
def test_a_secret_in_the_output_never_reaches_the_store(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    launched: int,
) -> None:
    fake = _fake_for(tmp_path, skills)
    monkeypatch.setattr(
        "skill_harness.subject.pi.launcher.subprocess.run",
        _after_launch(fake, launched, _say(_SECRET)),
    )
    spec = replace(_spec(tmp_path, skills, n_pairs=2), secret_env={"FAKE_KEY": _SECRET})
    with pytest.raises(SecretInEvidenceError, match="FAKE_KEY") as refused:
        run_paired_evaluation(spec, conn)
    assert _SECRET not in str(refused.value)
    assert len(fake.epoch_launches) == launched
    assert _evidence_rows(conn) == 0
    assert _SECRET not in "\n".join(conn.iterdump())


def test_a_secret_in_a_failed_epochs_facts_is_replaced_by_its_name(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An epoch that did not parse still stores what its session shows."""
    fake = _fake_for(tmp_path, skills, returncode=1)
    _install(monkeypatch, fake)
    monkeypatch.setattr(
        "skill_harness.subject.pi.runner.salvage_epoch",
        lambda *_: {"stop_reason": _SECRET, "served_models": (f"m-{_SECRET}", None)},
    )
    spec = replace(_spec(tmp_path, skills), secret_env={"FAKE_KEY": _SECRET})
    with pytest.raises(EpochExecutionError):
        run_paired_evaluation(spec, conn)
    dump = "\n".join(conn.iterdump())
    assert _SECRET not in dump
    assert "[FAKE_KEY]" in dump


def test_an_unchanged_run_that_keeps_its_secret_is_written(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _fake_for(tmp_path, skills)
    monkeypatch.setattr(
        "skill_harness.subject.pi.launcher.subprocess.run",
        _after_launch(fake, 1, _say("FAKE_KEY")),
    )
    spec = replace(
        _spec(tmp_path, skills, n_pairs=2), secret_env={"FAKE_KEY": _SECRET, "EMPTY": ""}
    )
    run_paired_evaluation(spec, conn)
    assert len(fake.epoch_launches) == 4
    assert conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0] == 4


def test_a_secret_already_in_the_pin_is_refused_before_spend(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A value such as HOME is part of the pinned paths, so every epoch would be refused."""
    fake = _fake_for(tmp_path, skills)
    _install(monkeypatch, fake)
    spec = replace(_spec(tmp_path, skills), secret_env={"HOME": str(tmp_path)})
    with pytest.raises(SecretInEvidenceError, match="HOME") as refused:
        run_paired_evaluation(spec, conn)
    assert str(tmp_path) not in str(refused.value)
    assert not fake.spent


def _execute(tmp_path: Path, config_json: str, monkeypatch: pytest.MonkeyPatch, run: Any) -> Any:
    monkeypatch.setattr("skill_harness.subject.pi.launcher.subprocess.run", run)
    config = tmp_path / "config.json"
    config.write_text(config_json, encoding="utf-8")
    stores = ["--evidence-db", str(tmp_path / "e.db"), "--runtime-db", str(tmp_path / "r.db")]
    return CliRunner().invoke(cli, ["run", "pi-paired", str(config), "--execute", *stores])


def test_the_command_tells_the_operator_which_key_leaked(
    tmp_path: Path, skills: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The CLI hides parse-refusal text, which can quote the capture. This text cannot."""
    monkeypatch.setenv("FAKE_KEY", _SECRET)
    config = json.loads(_config_json(_spec(tmp_path, skills)))
    config.pop("secret_env")
    config["secret_env_names"] = ["FAKE_KEY"]
    fake = _fake_for(tmp_path, skills)

    run = _after_launch(fake, 1, _say(_SECRET))
    result = _execute(tmp_path, json.dumps(config), monkeypatch, run)

    assert result.exit_code == 4, result.output
    assert "FAKE_KEY" in result.output
    assert "rotate the key" in result.output
    assert _SECRET not in result.output


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("pi", 30), PermissionError("denied")])
def test_a_version_probe_that_fails_mid_run_is_a_refusal_not_a_traceback(
    tmp_path: Path,
    skills: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    fake = _fake_for(tmp_path, skills)

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "--version" in argv and fake.epoch_launches:
            raise error
        return fake(argv, **kwargs)

    result = _execute(tmp_path, _config_json(_spec(tmp_path, skills)), monkeypatch, run)

    assert result.exit_code == 4, result.exception
    assert "--version did not run" in result.output
    assert len(fake.epoch_launches) == 1
