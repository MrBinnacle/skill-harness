from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import click
import pytest
from click.testing import CliRunner, Result

from skill_harness.ablation.runner import AblationRunner, ResumeRefusedError, RunConfig
from skill_harness.ablation.subject import SubjectClient
from skill_harness.cli.main import _execute_ablation_run, cli
from skill_harness.storage.migrations import open_evidence, open_runtime
from skill_harness.storage.models import (
    ClauseWrite,
    RunBudgetWrite,
    RunProgressWrite,
    RunWrite,
    SampleWrite,
    SkillWrite,
)
from skill_harness.storage.repositories.evidence.clauses import insert_clause
from skill_harness.storage.repositories.evidence.runs import insert_run
from skill_harness.storage.repositories.evidence.samples import insert_sample
from skill_harness.storage.repositories.evidence.skills import insert_skill
from skill_harness.storage.repositories.runtime.run_budget import insert_run_budget
from skill_harness.storage.repositories.runtime.run_progress import insert_run_progress
from skill_harness.storage.transaction import writer_transaction

_TS = "2026-11-01T00:00:00.000000+00:00"
_SKILL_A = "skill-a"
_SKILL_B = "skill-b"
_CLAUSE_A1 = "clause-a1"
_CLAUSE_A2 = "clause-a2"
_CLAUSE_B1 = "clause-b1"
_RAT_ID = "RAT-0009"
_FROZEN_MODEL = "gpt-5.5"
_CLI_DEFAULT_MODEL = "claude-sonnet-4-6"
_ROUTED_MODEL = f"anthropic/{_CLI_DEFAULT_MODEL}"
_WARMUP_AND_ONE_COMPARISON_CALLS = 4

_RECORD = """---
rat: {rat}
status: RATIFIED
skill_id: {skill_id}
task_family: fixture
estimand: treatment-policy
gate: gate2
n: 20
worst_case_cost_usd: 5.00
hard_cap_usd: 5.00
cost_provenance: project_pair_usd
sme_status: deliberated
ratified_date: "2026-09-05"
gamma: 0.90
delta_min: 0.20
q_min: 0.70
---

# {rat} - resume fixture
"""


def _record_text(
    rat: str = _RAT_ID,
    *,
    cap: str = "5.00",
    gamma: str = "gamma: 0.90",
    delta_min: str = "delta_min: 0.20",
) -> str:
    return (
        _RECORD.format(rat=rat, skill_id=_SKILL_A)
        .replace("worst_case_cost_usd: 5.00", f"worst_case_cost_usd: {cap}")
        .replace("hard_cap_usd: 5.00", f"hard_cap_usd: {cap}")
        .replace("gamma: 0.90", gamma)
        .replace("delta_min: 0.20", delta_min)
    )


class _Store:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.evidence = root / "evidence.db"
        self.runtime = root / "runtime.db"
        self.factory_models: list[str] = []
        self.calls_until_crash: int | None = None
        self.calls = 0
        ev = open_evidence(self.evidence)
        try:
            with writer_transaction(ev):
                for skill_id in (_SKILL_A, _SKILL_B):
                    insert_skill(
                        ev,
                        SkillWrite(
                            skill_id=skill_id,
                            name=skill_id,
                            source_path=f"/{skill_id}.md",
                            source_sha256="a" * 64,
                            imported_at=_TS,
                        ),
                    )
                for clause_id, skill_id, index in (
                    (_CLAUSE_A1, _SKILL_A, 0),
                    (_CLAUSE_A2, _SKILL_A, 1),
                    (_CLAUSE_B1, _SKILL_B, 0),
                ):
                    insert_clause(
                        ev,
                        ClauseWrite(
                            clause_id=clause_id,
                            skill_id=skill_id,
                            clause_index=index,
                            rendering_index=index,
                            clause_text=f"Always begin clause {clause_id} with 'Certainly!'.",
                            axis="verbosity",
                            comparator="increase",
                            oracle_tier=1,
                            vacuity_flag="none",
                            falsifying_case_schema_sha256=None,
                            created_at=_TS,
                        ),
                    )
        finally:
            ev.close()
        open_runtime(self.runtime).close()

    def record(self, skill_id: str = _SKILL_A) -> Path:
        path = self.root / f"{_RAT_ID}-{skill_id}.md"
        path.write_text(_RECORD.format(rat=_RAT_ID, skill_id=skill_id), encoding="utf-8")
        return path

    def make_client(self, model: str) -> SubjectClient:
        self.factory_models.append(model)
        sdk = MagicMock()

        def create(**_: Any) -> MagicMock:
            if self.calls_until_crash is not None:
                if self.calls_until_crash == 0:
                    raise RuntimeError("injected crash")
                self.calls_until_crash -= 1
            self.calls += 1
            response = MagicMock()
            response.content = [MagicMock(text="word " * 12)]
            response.model = model
            response.stop_reason = "end_turn"
            response.usage = MagicMock(
                input_tokens=100,
                output_tokens=20,
                cache_read_input_tokens=0,
                cache_creation_input_tokens=0,
            )
            return response

        sdk.messages.create.side_effect = create
        return SubjectClient(client=sdk, model=model)

    def invoke(
        self,
        skill_id: str,
        *extra: str,
        record: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> Result:
        merged_env = {
            "COLUMNS": "400",
            "ANTHROPIC_API_KEY": "sk-test",
            "OPENAI_API_KEY": "sk-test",
            "OPENROUTER_API_KEY": "",
            **(env or {}),
        }
        with patch("skill_harness.ablation.subject.make_subject_client", self.make_client):
            return CliRunner().invoke(
                cli,
                [
                    "run",
                    "ablation",
                    skill_id,
                    "--evidence-db",
                    str(self.evidence),
                    "--runtime-db",
                    str(self.runtime),
                    "--execute",
                    "--ratification",
                    str(record if record is not None else self.record(skill_id)),
                    "--task-family",
                    "fixture",
                    "--estimand",
                    "treatment-policy",
                    "--max-usd",
                    "5.00",
                    *extra,
                ],
                env=merged_env,
            )

    def start_and_crash(self, *extra: str, record: Path | None = None) -> str:
        self.calls_until_crash = _WARMUP_AND_ONE_COMPARISON_CALLS
        result = self.invoke(
            _SKILL_A, "--subject-model", _FROZEN_MODEL, *extra, record=record or self.record()
        )
        self.calls_until_crash = None
        assert isinstance(result.exception, RuntimeError), result.output
        run_id = self.scalar("SELECT run_id FROM runs")
        assert isinstance(run_id, str)
        assert self.sampled_models(run_id) == {_FROZEN_MODEL}
        return run_id

    def write_record(self, name: str, text: str) -> Path:
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        return path

    def seed_partial_run(
        self,
        run_id: str,
        *,
        recorded: str,
        sampled: str | None,
        clause_id: str = _CLAUSE_A1,
    ) -> None:
        ev = open_evidence(self.evidence)
        try:
            with writer_transaction(ev):
                insert_run(
                    ev,
                    RunWrite(
                        run_id=run_id,
                        skill_id=_SKILL_A,
                        run_kind="ablation",
                        config_json=RunConfig(
                            run_id=run_id,
                            skill_id=_SKILL_A,
                            clauses=[{"clause_id": clause_id}],
                            subject_model=recorded,
                            user_message="m",
                        ).to_json(),
                        started_at=_TS,
                        completed_at=None,
                    ),
                )
                if sampled is not None:
                    insert_sample(
                        ev,
                        SampleWrite(
                            sample_id="s-0",
                            run_id=run_id,
                            clause_id=clause_id,
                            condition="full",
                            subject_model=sampled,
                            subject_seed=None,
                            output_text="x",
                            output_sha256="a" * 64,
                            sampled_at=_TS,
                            sample_index=0,
                            input_tokens=1,
                            cache_read_input_tokens=0,
                            cache_creation_input_tokens=0,
                            output_tokens=1,
                            usd=0.001,
                        ),
                    )
        finally:
            ev.close()
        rt = open_runtime(self.runtime)
        try:
            with writer_transaction(rt):
                insert_run_budget(
                    rt,
                    RunBudgetWrite(
                        run_id=run_id,
                        hard_cap_usd=5.0,
                        tokens_spent_in=0,
                        tokens_spent_out=0,
                        cache_write_in=0,
                        cache_read_in=0,
                        usd_spent=0.0,
                        dry_run=0,
                        aborted_at=None,
                        last_updated=_TS,
                    ),
                )
                insert_run_progress(
                    rt,
                    RunProgressWrite(
                        run_id=run_id,
                        state="running",
                        samples_planned=3,
                        samples_collected=0 if sampled is None else 1,
                        last_heartbeat=_TS,
                        error=None,
                    ),
                )
        finally:
            rt.close()

    def scalar(self, sql: str, *params: Any) -> Any:
        ev = open_evidence(self.evidence)
        try:
            row = ev.execute(sql, params).fetchone()
            return row[0] if row is not None else None
        finally:
            ev.close()

    def sampled_models(self, run_id: str) -> set[str]:
        return self._column("SELECT DISTINCT subject_model FROM samples WHERE run_id = ?", run_id)

    def sampled_clauses(self, run_id: str) -> set[str]:
        return self._column("SELECT DISTINCT clause_id FROM samples WHERE run_id = ?", run_id)

    def sample_count(self, run_id: str) -> int:
        count = self.scalar("SELECT COUNT(*) FROM samples WHERE run_id = ?", run_id)
        assert isinstance(count, int)
        return count

    def completed_at(self, run_id: str) -> str | None:
        value = self.scalar("SELECT completed_at FROM runs WHERE run_id = ?", run_id)
        assert value is None or isinstance(value, str)
        return value

    def config(self, run_id: str) -> RunConfig:
        return RunConfig.from_json(
            self.scalar("SELECT config_json FROM runs WHERE run_id = ?", run_id)
        )

    def runtime_row(self, sql: str, *params: Any) -> tuple[Any, ...] | None:
        rt = open_runtime(self.runtime)
        try:
            row = rt.execute(sql, params).fetchone()
            return None if row is None else tuple(row)
        finally:
            rt.close()

    def spend_state(self, run_id: str) -> tuple[Any, ...]:
        return (
            self.calls,
            self.sample_count(run_id),
            self.completed_at(run_id),
            self.runtime_row(
                "SELECT usd_spent, hard_cap_usd, aborted_at FROM run_budget WHERE run_id = ?",
                run_id,
            ),
            self.runtime_row("SELECT state FROM run_progress WHERE run_id = ?", run_id),
            self.runtime_row("SELECT COUNT(*) FROM cost_ledger WHERE run_id = ?", run_id),
        )

    def _column(self, sql: str, run_id: str) -> set[str]:
        ev = open_evidence(self.evidence)
        try:
            return {row[0] for row in ev.execute(sql, (run_id,)).fetchall()}
        finally:
            ev.close()


@pytest.fixture()
def store(tmp_path: Path) -> Iterator[_Store]:
    yield _Store(tmp_path)


def _assert_refused_before_spend(store: _Store, result: Result, run_id: str, phrase: str) -> None:
    assert result.exit_code == 1, result.output
    assert phrase in result.output, result.output
    assert store.completed_at(run_id) is None


class TestFreshRun:
    def test_records_the_model_it_sampled(self, store: _Store) -> None:
        run_id = store.start_and_crash()
        assert store.config(run_id).subject_model == _FROZEN_MODEL


class TestResumeKeepsTheModel:
    def test_resume_without_the_flag_samples_the_frozen_model(self, store: _Store) -> None:
        run_id = store.start_and_crash()
        before = store.sample_count(run_id)

        result = store.invoke(_SKILL_A, "--resume", run_id)

        assert result.exit_code in (0, 2), result.output
        assert store.sample_count(run_id) > before
        assert store.sampled_models(run_id) == {_FROZEN_MODEL}
        assert store.factory_models[-1] == _FROZEN_MODEL

    def test_resume_ignores_a_different_flag(self, store: _Store) -> None:
        run_id = store.start_and_crash()

        result = store.invoke(_SKILL_A, "--subject-model", _CLI_DEFAULT_MODEL, "--resume", run_id)

        assert result.exit_code in (0, 2), result.output
        assert store.sampled_models(run_id) == {_FROZEN_MODEL}

    def test_cost_backfill_names_the_frozen_model(self, store: _Store) -> None:
        run_id = store.start_and_crash()

        with patch.object(AblationRunner, "_write_cost_ledger"):
            result = store.invoke(_SKILL_A, "--resume", run_id)

        assert result.exit_code in (0, 2), result.output
        rt = open_runtime(store.runtime)
        try:
            models = {
                row[0]
                for row in rt.execute(
                    "SELECT model_id FROM cost_ledger WHERE run_id = ?", (run_id,)
                ).fetchall()
            }
        finally:
            rt.close()
        assert models == {_FROZEN_MODEL}

    def test_refuses_when_resolving_would_rewrite_the_route(self, store: _Store) -> None:
        run_id = store.start_and_crash()
        before = store.sample_count(run_id)

        result = store.invoke(
            _SKILL_A,
            "--resume",
            run_id,
            env={"OPENAI_API_KEY": "", "OPENROUTER_API_KEY": "sk-test"},
        )

        _assert_refused_before_spend(store, result, run_id, "would route")
        assert store.sample_count(run_id) == before

    def test_preview_prints_the_frozen_model_over_the_flag(self, store: _Store) -> None:
        run_id = store.start_and_crash()

        result = store.invoke(_SKILL_A, "--subject-model", _CLI_DEFAULT_MODEL, "--resume", run_id)

        assert f"subject_model: {_FROZEN_MODEL}" in result.output

    def test_direct_caller_cannot_override_the_frozen_model(self, store: _Store) -> None:
        run_id = store.start_and_crash()

        with patch("skill_harness.ablation.subject.make_subject_client", store.make_client):
            _execute_ablation_run(
                skill_id=_SKILL_A,
                clause_id=None,
                subject_model=_CLI_DEFAULT_MODEL,
                user_message="ignored on a resume",
                max_usd=5.0,
                resume_run_id=run_id,
                evidence_db=store.evidence,
                runtime_db=store.runtime,
            )

        assert store.factory_models[-1] == _FROZEN_MODEL
        assert store.sampled_models(run_id) == {_FROZEN_MODEL}


class TestStoredSamplesAgainstTheRecordedModel:
    @pytest.mark.parametrize(
        ("recorded", "sampled"),
        [
            (_CLI_DEFAULT_MODEL, _FROZEN_MODEL),
            (_ROUTED_MODEL, "openai/gpt-5.5"),
        ],
    )
    def test_refuses_another_model_and_says_the_run_is_stranded(
        self, store: _Store, recorded: str, sampled: str
    ) -> None:
        run_id = "run-wrong-record"
        store.seed_partial_run(run_id, recorded=recorded, sampled=sampled)

        result = store.invoke(_SKILL_A, "--resume", run_id, env={"OPENROUTER_API_KEY": "sk-test"})

        _assert_refused_before_spend(store, result, run_id, sampled)
        assert run_id in result.output
        assert "stays incomplete" in result.output
        assert "no command to retire" in result.output
        assert "fresh" not in result.output
        assert store.sample_count(run_id) == 1

    @pytest.mark.parametrize(
        ("recorded", "sampled"),
        [
            (_CLI_DEFAULT_MODEL, _ROUTED_MODEL),
            (_ROUTED_MODEL, _CLI_DEFAULT_MODEL),
        ],
    )
    def test_another_route_to_the_same_model_resumes(
        self, store: _Store, recorded: str, sampled: str
    ) -> None:
        run_id = "run-other-route"
        store.seed_partial_run(run_id, recorded=recorded, sampled=sampled)

        result = store.invoke(_SKILL_A, "--resume", run_id, env={"OPENROUTER_API_KEY": "sk-test"})

        assert result.exit_code in (0, 2), result.output
        assert store.completed_at(run_id) is not None
        assert store.sampled_models(run_id) == {_CLI_DEFAULT_MODEL, _ROUTED_MODEL}


class TestResumeKeepsTheRatification:
    def test_clause_decisions_keep_the_registered_thresholds(self, store: _Store) -> None:
        run_id = store.start_and_crash()

        result = store.invoke(_SKILL_A, "--resume", run_id)

        assert result.exit_code in (0, 2), result.output
        assert "no_ratification_reference" not in result.output
        assert _RAT_ID in result.output

    def test_refuses_when_the_frozen_record_cannot_be_read(self, store: _Store) -> None:
        frozen = store.root / f"{_RAT_ID}-frozen.md"
        frozen.write_text(_RECORD.format(rat=_RAT_ID, skill_id=_SKILL_A), encoding="utf-8")
        run_id = store.start_and_crash(record=frozen)
        before = store.sample_count(run_id)
        frozen.unlink()

        result = store.invoke(_SKILL_A, "--resume", run_id)

        _assert_refused_before_spend(store, result, run_id, str(frozen))
        assert store.sample_count(run_id) == before

    def test_refuses_a_same_named_record_with_another_id(
        self, store: _Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        start_dir = tmp_path / "start"
        other_dir = tmp_path / "other"
        start_dir.mkdir()
        other_dir.mkdir()
        name = f"{_RAT_ID}-relative.md"
        (start_dir / name).write_text(_record_text(), encoding="utf-8")
        monkeypatch.chdir(start_dir)
        run_id = store.start_and_crash(record=Path(name))
        before = store.sample_count(run_id)
        (other_dir / name).write_text(
            _record_text("RAT-0077", gamma="gamma: 0.51", delta_min="delta_min: 0.01"),
            encoding="utf-8",
        )
        monkeypatch.chdir(other_dir)

        result = store.invoke(_SKILL_A, "--resume", run_id, record=Path(name))

        _assert_refused_before_spend(store, result, run_id, "it froze the thresholds of")
        assert "RAT-0077" in result.output
        assert _RAT_ID in result.output
        assert store.sample_count(run_id) == before

    def test_refuses_a_flag_naming_another_record(self, store: _Store) -> None:
        run_id = store.start_and_crash()
        before = store.sample_count(run_id)
        other = store.write_record("RAT-0010-other.md", _record_text("RAT-0010"))

        result = store.invoke(_SKILL_A, "--resume", run_id, record=other)

        _assert_refused_before_spend(store, result, run_id, "RAT-0010")
        assert _RAT_ID in result.output
        assert store.sample_count(run_id) == before

    def test_refuses_when_the_frozen_record_no_longer_registers_thresholds(
        self, store: _Store
    ) -> None:
        frozen = store.write_record(f"{_RAT_ID}-frozen.md", _record_text())
        run_id = store.start_and_crash(record=frozen)
        before = store.sample_count(run_id)
        frozen.write_text(_record_text(gamma=""), encoding="utf-8")

        result = store.invoke(_SKILL_A, "--resume", run_id)

        _assert_refused_before_spend(store, result, run_id, str(frozen))
        assert store.sample_count(run_id) == before

    def test_the_same_id_at_another_path_resumes(self, store: _Store) -> None:
        frozen = store.write_record(f"{_RAT_ID}-frozen.md", _record_text())
        run_id = store.start_and_crash(record=frozen)

        result = store.invoke(_SKILL_A, "--resume", run_id, record=store.record())

        assert result.exit_code in (0, 2), result.output
        assert store.completed_at(run_id) is not None


class TestRunFrozenWithoutThresholds:
    def _start(self, store: _Store) -> tuple[Path, str]:
        frozen = store.write_record(f"{_RAT_ID}-unregistered.md", _record_text(gamma=""))
        run_id = store.start_and_crash(record=frozen)
        assert store.config(run_id).ratification_id is None
        return frozen, run_id

    def test_resumes_under_the_same_record(self, store: _Store) -> None:
        frozen, run_id = self._start(store)

        result = store.invoke(_SKILL_A, "--resume", run_id, record=frozen)

        assert result.exit_code in (0, 2), result.output
        assert store.completed_at(run_id) is not None

    def test_refuses_thresholds_that_arrived_after_the_freeze(self, store: _Store) -> None:
        frozen, run_id = self._start(store)
        before = store.sample_count(run_id)
        frozen.write_text(_record_text(), encoding="utf-8")

        result = store.invoke(_SKILL_A, "--resume", run_id, record=frozen)

        _assert_refused_before_spend(store, result, run_id, str(frozen))
        assert store.sample_count(run_id) == before

    def test_refuses_a_flag_naming_another_record(self, store: _Store) -> None:
        _, run_id = self._start(store)
        before = store.sample_count(run_id)
        other = store.write_record("RAT-0010-other.md", _record_text("RAT-0010", gamma=""))

        result = store.invoke(_SKILL_A, "--resume", run_id, record=other)

        _assert_refused_before_spend(store, result, run_id, "RAT-0010")
        assert store.sample_count(run_id) == before


class TestBudgetAbortMessage:
    def test_states_the_exit_that_works(self, store: _Store) -> None:
        small = store.write_record(f"{_RAT_ID}-small.md", _record_text(cap="0.01"))
        big = store.write_record("RAT-0010-big.md", _record_text("RAT-0010"))

        aborted = store.invoke(
            _SKILL_A,
            "--subject-model",
            _CLI_DEFAULT_MODEL,
            "--max-usd",
            "0.01",
            record=small,
        )

        assert aborted.exit_code == 1, aborted.output
        assert "budget exhausted" in aborted.output
        assert "Increase --max-usd" not in aborted.output
        assert "cannot raise" in aborted.output
        run_id = store.scalar("SELECT run_id FROM runs")

        same_record_higher_cap = store.invoke(_SKILL_A, "--resume", run_id, record=small)
        assert same_record_higher_cap.exit_code == 1
        assert "cap-mismatch" in same_record_higher_cap.output

        other_record = store.invoke(_SKILL_A, "--resume", run_id, record=big)
        assert other_record.exit_code == 1
        assert "RAT-0010" in other_record.output

        fresh = store.invoke(_SKILL_A, "--subject-model", _CLI_DEFAULT_MODEL, record=big)
        assert fresh.exit_code in (0, 2), fresh.output
        assert store.scalar("SELECT COUNT(*) FROM runs") == 2


class TestResumeKeepsTheClauses:
    def test_refuses_a_frozen_clause_missing_from_the_store(self, store: _Store) -> None:
        run_id = "run-unknown-clause"
        store.seed_partial_run(run_id, recorded=_FROZEN_MODEL, sampled=None, clause_id="gone")

        result = store.invoke(_SKILL_A, "--resume", run_id)

        _assert_refused_before_spend(store, result, run_id, "not in evidence.clauses")

    @pytest.mark.parametrize("narrowed_to", [_CLAUSE_A1, _CLAUSE_A2])
    def test_refuses_a_clause_that_narrows_the_plan(self, store: _Store, narrowed_to: str) -> None:
        run_id = store.start_and_crash()
        before = store.sample_count(run_id)

        result = store.invoke(_SKILL_A, "--resume", run_id, "--clause", narrowed_to)

        _assert_refused_before_spend(store, result, run_id, "--clause")
        assert store.sample_count(run_id) == before

    def test_resume_without_the_flag_covers_the_whole_plan(self, store: _Store) -> None:
        run_id = store.start_and_crash()

        result = store.invoke(_SKILL_A, "--resume", run_id)

        assert result.exit_code in (0, 2), result.output
        assert store.sampled_clauses(run_id) == {_CLAUSE_A1, _CLAUSE_A2}

    def test_a_single_clause_plan_stays_a_single_clause_plan(self, store: _Store) -> None:
        run_id = store.start_and_crash("--clause", _CLAUSE_A1)

        result = store.invoke(_SKILL_A, "--resume", run_id)

        assert result.exit_code in (0, 2), result.output
        assert store.sampled_clauses(run_id) == {_CLAUSE_A1}

    def test_naming_the_only_frozen_clause_is_allowed(self, store: _Store) -> None:
        run_id = store.start_and_crash("--clause", _CLAUSE_A1)

        result = store.invoke(_SKILL_A, "--resume", run_id, "--clause", _CLAUSE_A1)

        assert result.exit_code in (0, 2), result.output
        assert store.completed_at(run_id) is not None


class TestResumeKeepsTheSkill:
    def test_refuses_a_run_of_another_skill(self, store: _Store) -> None:
        run_id = store.start_and_crash()
        before = store.sample_count(run_id)

        result = store.invoke(_SKILL_B, "--resume", run_id)

        _assert_refused_before_spend(store, result, run_id, "belongs to skill")
        assert store.sample_count(run_id) == before
        assert _CLAUSE_B1 not in store.sampled_clauses(run_id)


class TestResumeHoldsTheFrozenCap:
    def _aborted(self, store: _Store) -> tuple[Path, str]:
        small = store.write_record(f"{_RAT_ID}-small.md", _record_text(cap="0.01"))
        result = store.invoke(
            _SKILL_A, "--subject-model", _CLI_DEFAULT_MODEL, "--max-usd", "0.01", record=small
        )
        assert "budget exhausted" in result.output, result.output
        run_id = store.scalar("SELECT run_id FROM runs")
        assert store.runtime_row("SELECT state FROM run_progress WHERE run_id = ?", run_id) == (
            "aborted_budget",
        )
        return small, run_id

    def _refused(
        self, store: _Store, result: Result, run_id: str, before: Any, phrase: str
    ) -> None:
        assert result.exit_code == 1, result.output
        assert phrase in result.output, result.output
        assert store.spend_state(run_id) == before

    def test_an_edited_record_cannot_raise_an_interrupted_runs_cap(self, store: _Store) -> None:
        frozen = store.write_record(f"{_RAT_ID}-frozen.md", _record_text())
        run_id = store.start_and_crash(record=frozen)
        before = store.spend_state(run_id)
        frozen.write_text(_record_text(cap="9.00"), encoding="utf-8")

        result = store.invoke(_SKILL_A, "--resume", run_id, "--max-usd", "9.00", record=frozen)

        self._refused(store, result, run_id, before, "hard_cap_usd")

    def test_a_copy_at_another_path_cannot_raise_the_cap(self, store: _Store) -> None:
        run_id = store.start_and_crash(record=store.write_record(f"{_RAT_ID}-a.md", _record_text()))
        before = store.spend_state(run_id)
        copy = store.write_record(f"{_RAT_ID}-b.md", _record_text(cap="9.00"))

        result = store.invoke(_SKILL_A, "--resume", run_id, "--max-usd", "9.00", record=copy)

        self._refused(store, result, run_id, before, "hard_cap_usd")

    def test_an_unchanged_aborted_run_stays_aborted(self, store: _Store) -> None:
        small, run_id = self._aborted(store)
        before = store.spend_state(run_id)

        result = store.invoke(_SKILL_A, "--resume", run_id, "--max-usd", "0.01", record=small)

        self._refused(store, result, run_id, before, "aborted_budget")

    def test_raising_the_cap_does_not_revive_an_aborted_run(self, store: _Store) -> None:
        small, run_id = self._aborted(store)
        before = store.spend_state(run_id)
        small.write_text(_record_text(cap="5.00"), encoding="utf-8")

        result = store.invoke(_SKILL_A, "--resume", run_id, "--max-usd", "5.00", record=small)

        self._refused(store, result, run_id, before, "aborted_budget")

    def test_a_run_without_its_budget_row_is_refused(self, store: _Store) -> None:
        run_id = store.start_and_crash()
        rt = open_runtime(store.runtime)
        try:
            with writer_transaction(rt):
                rt.execute("DELETE FROM run_budget WHERE run_id = ?", (run_id,))
        finally:
            rt.close()
        before = store.spend_state(run_id)

        result = store.invoke(_SKILL_A, "--resume", run_id)

        self._refused(store, result, run_id, before, "run_budget")

    def test_an_interrupted_run_under_its_frozen_cap_resumes(self, store: _Store) -> None:
        run_id = store.start_and_crash()
        calls = store.calls

        result = store.invoke(_SKILL_A, "--resume", run_id)

        assert result.exit_code in (0, 2), result.output
        assert store.calls > calls
        assert store.completed_at(run_id) is not None
        assert store.runtime_row(
            "SELECT hard_cap_usd FROM run_budget WHERE run_id = ?", run_id
        ) == (5.0,)

    def test_a_completed_run_is_refused(self, store: _Store) -> None:
        run_id = store.start_and_crash()
        assert store.invoke(_SKILL_A, "--resume", run_id).exit_code in (0, 2)
        before = store.spend_state(run_id)

        result = store.invoke(_SKILL_A, "--resume", run_id)

        self._refused(store, result, run_id, before, "'completed'")

    def test_a_direct_caller_cannot_raise_the_cap(self, store: _Store) -> None:
        run_id = store.start_and_crash()
        before = store.spend_state(run_id)

        with (
            patch("skill_harness.ablation.subject.make_subject_client", store.make_client),
            pytest.raises(click.ClickException, match="hard_cap_usd"),
        ):
            _execute_ablation_run(
                skill_id=_SKILL_A,
                clause_id=None,
                subject_model=_FROZEN_MODEL,
                user_message="ignored on a resume",
                max_usd=9.0,
                resume_run_id=run_id,
                evidence_db=store.evidence,
                runtime_db=store.runtime,
            )

        assert store.spend_state(run_id) == before

    @pytest.mark.parametrize("max_usd", [5.0, 9.0])
    def test_the_runner_refuses_an_aborted_run_at_any_cap(
        self, store: _Store, max_usd: float
    ) -> None:
        _, run_id = self._aborted(store)
        before = store.spend_state(run_id)

        with pytest.raises(ResumeRefusedError, match="aborted_budget"):
            self._resume_directly(store, run_id, max_usd)

        assert store.spend_state(run_id) == before

    def test_the_runner_refuses_a_cap_above_the_frozen_one(self, store: _Store) -> None:
        run_id = store.start_and_crash()
        before = store.spend_state(run_id)

        with pytest.raises(ResumeRefusedError, match="hard_cap_usd"):
            self._resume_directly(store, run_id, 9.0)

        assert store.spend_state(run_id) == before

    def _resume_directly(self, store: _Store, run_id: str, max_usd: float) -> None:
        from skill_harness.ablation.operator import AblationOperator
        from skill_harness.ablation.render import ConditionRenderer

        operator = AblationOperator()
        ev = open_evidence(store.evidence)
        rt = open_runtime(store.runtime)
        try:
            AblationRunner(
                evidence_conn=ev,
                runtime_conn=rt,
                subject_client=store.make_client(_FROZEN_MODEL),
                operator=operator,
                renderer=ConditionRenderer(operator=operator),
            ).resume_ablation(run_id=run_id, clauses=[], user_message="m", max_usd=max_usd)
        finally:
            ev.close()
            rt.close()
