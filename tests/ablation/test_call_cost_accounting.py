"""A recorded call's cost reaches runtime accounting on every path that ends a run (#917, #918).

A crash is a ``RuntimeError`` raised by a patched write after the previous commit
returned. SQLite commits are atomic, so a process that dies there leaves the same
rows. A lost runtime write is the same patched write turned into a no-op, so the run
carries on to a terminal path with the gap still open.

The fake provider prices every call at its own token count and sums the bill itself.
The warmup costs more than any lost sample, so a repair that compares evidence with
``run_budget.usd_spent`` (which also holds the warmup) cannot hide behind it.
"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from click.testing import Result

from skill_harness.ablation import reconciler as reconciler_module
from skill_harness.ablation import runner as runner_module
from skill_harness.ablation.arms import ArmSpec
from skill_harness.ablation.reconciler import reconcile_run_cost
from skill_harness.ablation.runner import AblationRunner, BudgetAbortedError
from skill_harness.ablation.subject import (
    SubjectCallError,
    SubjectClient,
    _estimate_usd,
    project_call_cost,
)
from skill_harness.cli.main import _check_daily_cap, _DailyCapExceededError
from skill_harness.storage.migrations import open_db, open_evidence, open_runtime
from skill_harness.storage.models import CostLedgerWrite
from skill_harness.storage.repositories.runtime.cost_ledger import insert_cost_ledger_entry
from skill_harness.storage.repositories.runtime.run_budget import (
    get_run_budget_by_id,
    update_run_budget_spend,
)
from skill_harness.storage.transaction import writer_transaction
from tests.ablation.test_resume_frozen_plan import (
    _CLAUSE_A1,
    _FROZEN_MODEL,
    _RAT_ID,
    _SKILL_A,
    _record_text,
    _Store,
)

_EPS = 1e-9
_WARMUP_TOKENS = 3000
_OUTPUT_TOKENS = 20
_ARM_MODEL = "claude-sonnet-4-6"
# Call 0 is the warmup, so call 2 is the second recorded sample.
_LOST_CALL = 2
# A failed call's cost is never recorded as zero; the error names it unknown.
_UNKNOWN_COST_FAILURE = "subject_call_failed (cost of the failed attempts unknown): "


def _input_tokens(call: int) -> int:
    return _WARMUP_TOKENS if call == 0 else 100 + 37 * call


def _call_usd(model: str, call: int) -> float:
    return _estimate_usd(model, _input_tokens(call), 0, 0, _OUTPUT_TOKENS)


class _BillingStore(_Store):
    """The resume fixture store, with a provider that bills each call at its own price."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.billed_calls = 0
        self.billed_usd = 0.0
        self.fail_at: int | None = None
        self.input_token_overrides: dict[int, int] = {}

    def make_client(self, model: str) -> SubjectClient:
        sdk = MagicMock()

        def create(**_: Any) -> MagicMock:
            if self.billed_calls == self.fail_at:
                raise SubjectCallError("injected provider refusal", transient=False)
            input_tokens = self.input_token_overrides.get(
                self.billed_calls, _input_tokens(self.billed_calls)
            )
            self.billed_calls += 1
            self.billed_usd += _estimate_usd(model, input_tokens, 0, 0, _OUTPUT_TOKENS)
            response = MagicMock()
            response.content = [MagicMock(text="word " * 12)]
            response.model = model
            response.stop_reason = "end_turn"
            response.usage = MagicMock(
                input_tokens=input_tokens,
                output_tokens=_OUTPUT_TOKENS,
                cache_read_input_tokens=0,
                cache_creation_input_tokens=0,
            )
            return response

        sdk.messages.create.side_effect = create
        return SubjectClient(client=sdk, model=model)

    def fresh(self, cap: str = "5.00") -> Result:
        record = self.write_record(f"{_RAT_ID}-{cap}.md", _record_text(cap=cap))
        return self.invoke(
            _SKILL_A,
            "--subject-model",
            _FROZEN_MODEL,
            "--clause",
            _CLAUSE_A1,
            "--max-usd",
            cap,
            record=record,
        )

    def resume(self, run_id: str, cap: str = "5.00") -> Result:
        record = self.write_record(f"{_RAT_ID}-{cap}.md", _record_text(cap=cap))
        return self.invoke(_SKILL_A, "--resume", run_id, "--max-usd", cap, record=record)

    def run_id(self) -> str:
        run_id = self.scalar("SELECT run_id FROM runs")
        assert isinstance(run_id, str)
        return run_id

    def evidence_usd(self, run_id: str) -> float:
        return float(
            self.scalar(
                "SELECT COALESCE(SUM(usd), 0) FROM ("
                "SELECT usd FROM samples WHERE run_id = ? "
                "UNION ALL SELECT usd FROM arm_samples WHERE run_id = ?)",
                run_id,
                run_id,
            )
        )

    def evidence_rows(self, run_id: str) -> int:
        return int(
            self.scalar(
                "SELECT (SELECT COUNT(*) FROM samples WHERE run_id = ?)"
                " + (SELECT COUNT(*) FROM arm_samples WHERE run_id = ?)",
                run_id,
                run_id,
            )
        )

    def duplicate_slots(self, run_id: str) -> int:
        return int(
            self.scalar(
                "SELECT COUNT(*) FROM (SELECT 1 FROM samples WHERE run_id = ?"
                " GROUP BY clause_id, condition, sample_index HAVING COUNT(*) > 1)",
                run_id,
            )
        )

    def ledger_usd(self, run_id: str) -> float:
        row = self.runtime_row(
            "SELECT COALESCE(SUM(usd), 0) FROM cost_ledger WHERE run_id = ?", run_id
        )
        assert row is not None
        return float(row[0])

    def budget_usd(self, run_id: str) -> float:
        row = self.runtime_row("SELECT usd_spent FROM run_budget WHERE run_id = ?", run_id)
        assert row is not None
        return float(row[0])

    def progress(self, run_id: str) -> tuple[Any, ...]:
        row = self.runtime_row("SELECT state, error FROM run_progress WHERE run_id = ?", run_id)
        assert row is not None
        return row

    def aborted_at(self, run_id: str) -> str | None:
        row = self.runtime_row("SELECT aborted_at FROM run_budget WHERE run_id = ?", run_id)
        assert row is not None
        value = row[0]
        assert value is None or isinstance(value, str)
        return value

    def runtime_rows(self, run_id: str) -> tuple[Any, ...]:
        rt = open_runtime(self.runtime)
        try:
            return tuple(
                tuple(tuple(r) for r in rt.execute(sql, (run_id,)).fetchall())
                for sql in (
                    "SELECT * FROM run_budget WHERE run_id = ?",
                    "SELECT * FROM run_progress WHERE run_id = ?",
                    "SELECT * FROM cost_ledger WHERE run_id = ? ORDER BY ledger_id",
                )
            )
        finally:
            rt.close()

    def arms_runner(self) -> AblationRunner:
        return AblationRunner(
            evidence_conn=open_evidence(self.evidence),
            runtime_conn=open_runtime(self.runtime),
            subject_client=self.make_client(_ARM_MODEL),
            scorers={"verbosity": lambda t: float(len(t.split()))},
            max_retries=0,
            retry_delay_s=0.0,
        )


@pytest.fixture()
def store(tmp_path: Path) -> Iterator[_BillingStore]:
    yield _BillingStore(tmp_path)


def _replaced(target: Any, name: str, calls: set[int], action: Callable[[str], Any]) -> Any:
    original = getattr(target, name)
    seen = 0

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        nonlocal seen
        seen += 1
        if seen in calls:
            return action(name)
        return original(*args, **kwargs)

    return patch.object(target, name, wrapper)


def _crash(name: str) -> None:
    raise RuntimeError(f"injected crash before {name}")


def _dies(target: Any, name: str, *, nth: int = 1) -> Any:
    return _replaced(target, name, {nth}, _crash)


def _drops(target: Any, name: str, calls: set[int]) -> Any:
    return _replaced(target, name, calls, lambda _: None)


@contextmanager
def _loses_runtime_write_of_call(call: int) -> Iterator[None]:
    """The sample from provider call ``call`` reaches evidence and never reaches runtime.

    The warmup is the first ``update_run_budget_spend`` call, so a sample's budget
    write is one call later than its ledger write.
    """
    with ExitStack() as stack:
        stack.enter_context(_drops(runner_module, "insert_cost_ledger_entry", {call}))
        stack.enter_context(_drops(runner_module, "update_run_budget_spend", {call + 1}))
        yield


def _crashed(result: Result) -> None:
    assert isinstance(result.exception, RuntimeError), result.output
    assert "injected crash" in str(result.exception)


def _assert_every_call_accounted(store: _BillingStore, run_id: str, model: str) -> None:
    evidence = store.evidence_usd(run_id)
    warmup = _call_usd(model, 0)
    assert store.billed_calls == store.evidence_rows(run_id) + 1
    assert store.billed_usd == pytest.approx(evidence + warmup, abs=_EPS)
    assert store.ledger_usd(run_id) == pytest.approx(evidence, abs=_EPS)
    assert store.budget_usd(run_id) == pytest.approx(evidence + warmup, abs=_EPS)


class TestCrashBetweenEvidenceAndRuntime:
    def test_resume_repairs_the_sample_the_crash_left_out_of_runtime(
        self, store: _BillingStore
    ) -> None:
        with _dies(runner_module, "insert_cost_ledger_entry", nth=_LOST_CALL):
            _crashed(store.fresh())
        run_id = store.run_id()

        result = store.resume(run_id)

        assert result.exit_code in (0, 2), result.output
        assert store.duplicate_slots(run_id) == 0
        _assert_every_call_accounted(store, run_id, _FROZEN_MODEL)

    def test_the_ledger_row_and_the_budget_increment_commit_together(
        self, store: _BillingStore
    ) -> None:
        with _dies(runner_module, "update_run_budget_spend", nth=_LOST_CALL + 1):
            _crashed(store.fresh())
        run_id = store.run_id()

        warmup = _call_usd(_FROZEN_MODEL, 0)
        assert store.ledger_usd(run_id) + warmup == pytest.approx(
            store.budget_usd(run_id), abs=_EPS
        )

        result = store.resume(run_id)

        assert result.exit_code in (0, 2), result.output
        _assert_every_call_accounted(store, run_id, _FROZEN_MODEL)

    def test_repeated_crashes_and_recoveries_count_each_call_once(
        self, store: _BillingStore
    ) -> None:
        with _dies(runner_module, "insert_cost_ledger_entry", nth=_LOST_CALL):
            _crashed(store.fresh())
        run_id = store.run_id()
        for _ in range(3):
            with _dies(runner_module, "insert_cost_ledger_entry", nth=1):
                _crashed(store.resume(run_id))

        result = store.resume(run_id)

        assert result.exit_code in (0, 2), result.output
        assert store.duplicate_slots(run_id) == 0
        _assert_every_call_accounted(store, run_id, _FROZEN_MODEL)

        settled = store.runtime_rows(run_id)
        calls = store.billed_calls
        for _ in range(3):
            ev, rt = open_evidence(store.evidence), open_runtime(store.runtime)
            try:
                reconcile_run_cost(ev, rt, run_id, _FROZEN_MODEL)
            finally:
                ev.close()
                rt.close()
            assert store.resume(run_id).exit_code == 1
        assert store.runtime_rows(run_id) == settled
        assert store.billed_calls == calls

    def test_resume_raises_a_budget_left_below_the_evidence(self, store: _BillingStore) -> None:
        lost_budget_writes = set(range(2, 14))
        with ExitStack() as stack:
            stack.enter_context(
                _drops(runner_module, "update_run_budget_spend", lost_budget_writes)
            )
            stack.enter_context(_dies(runner_module, "insert_cost_ledger_entry", nth=14))
            _crashed(store.fresh())
        run_id = store.run_id()
        assert store.budget_usd(run_id) < store.evidence_usd(run_id)

        store.resume(run_id)

        assert store.budget_usd(run_id) >= store.evidence_usd(run_id) - _EPS


class TestBudgetAbort:
    _CAP = "0.10"

    def test_an_abort_after_a_lost_runtime_write_reconciles_before_it_ends(
        self, store: _BillingStore
    ) -> None:
        with _loses_runtime_write_of_call(_LOST_CALL):
            result = store.fresh(self._CAP)
        assert "per-run budget exhausted" in result.output, result.output
        run_id = store.run_id()

        assert store.progress(run_id)[0] == "aborted_budget"
        assert store.aborted_at(run_id) is not None
        _assert_every_call_accounted(store, run_id, _FROZEN_MODEL)

        lost = _call_usd(_FROZEN_MODEL, _LOST_CALL)
        with pytest.raises(_DailyCapExceededError):
            _check_daily_cap(store.runtime, store.evidence_usd(run_id) - lost / 2)

        settled = store.runtime_rows(run_id)
        calls = store.billed_calls
        assert store.resume(run_id, self._CAP).exit_code == 1
        assert store.runtime_rows(run_id) == settled
        assert store.billed_calls == calls

    def test_an_interrupted_reconcile_leaves_the_run_resumable_not_ended(
        self, store: _BillingStore
    ) -> None:
        with (
            _loses_runtime_write_of_call(_LOST_CALL),
            _dies(reconciler_module, "insert_cost_ledger_entry"),
        ):
            _crashed(store.fresh(self._CAP))
        run_id = store.run_id()
        assert store.progress(run_id)[0] == "running"
        calls = store.billed_calls

        result = store.resume(run_id, self._CAP)

        assert "per-run budget exhausted" in result.output, result.output
        assert store.billed_calls == calls
        assert store.progress(run_id)[0] == "aborted_budget"
        _assert_every_call_accounted(store, run_id, _FROZEN_MODEL)


class TestOtherTerminalPaths:
    def test_completion_reconciles_the_budget_as_well_as_the_ledger(
        self, store: _BillingStore
    ) -> None:
        with _loses_runtime_write_of_call(_LOST_CALL):
            result = store.fresh()

        assert result.exit_code in (0, 2), result.output
        run_id = store.run_id()
        assert store.progress(run_id)[0] == "completed"
        assert store.aborted_at(run_id) is None
        _assert_every_call_accounted(store, run_id, _FROZEN_MODEL)

    def test_a_failed_subject_call_ends_the_run_failed_and_reconciled(
        self, store: _BillingStore
    ) -> None:
        store.fail_at = 5
        with _loses_runtime_write_of_call(_LOST_CALL):
            result = store.fresh()
        assert isinstance(result.exception, SubjectCallError), result.output
        store.fail_at = None
        run_id = store.run_id()

        state, error = store.progress(run_id)
        assert state == "failed"
        assert error is not None and error.startswith(_UNKNOWN_COST_FAILURE)
        assert store.aborted_at(run_id) is None
        _assert_every_call_accounted(store, run_id, _FROZEN_MODEL)

        calls = store.billed_calls
        assert store.resume(run_id).exit_code == 1
        assert store.billed_calls == calls


class TestDeclaredArmPath:
    _ARMS = (
        ArmSpec(name="parent_only", body_texts=("Parent card body.",)),
        ArmSpec(name="both", body_texts=("Parent card body.", "Sibling body.")),
    )

    def _run(self, store: _BillingStore, max_usd: float = 10.0) -> None:
        runner = store.arms_runner()
        try:
            runner.run_arms(
                skill_id=_SKILL_A,
                arms=self._ARMS,
                user_message="Write a paragraph about testing.",
                samples_per_arm=8,
                max_usd=max_usd,
            )
        finally:
            runner._evidence.close()
            runner._runtime.close()

    def test_completion_reconciles_a_lost_runtime_write(self, store: _BillingStore) -> None:
        with _loses_runtime_write_of_call(_LOST_CALL):
            self._run(store)
        run_id = store.run_id()

        assert store.progress(run_id)[0] == "completed"
        _assert_every_call_accounted(store, run_id, _ARM_MODEL)

    def test_a_budget_abort_reconciles_a_lost_runtime_write(self, store: _BillingStore) -> None:
        with _loses_runtime_write_of_call(_LOST_CALL), pytest.raises(BudgetAbortedError):
            self._run(store, max_usd=0.025)
        run_id = store.run_id()

        assert store.progress(run_id)[0] == "aborted_budget"
        _assert_every_call_accounted(store, run_id, _ARM_MODEL)

    def test_a_failed_subject_call_ends_the_run_failed_and_reconciled(
        self, store: _BillingStore
    ) -> None:
        store.fail_at = 4
        with _loses_runtime_write_of_call(_LOST_CALL), pytest.raises(SubjectCallError):
            self._run(store)
        run_id = store.run_id()

        state, error = store.progress(run_id)
        assert state == "failed"
        assert error is not None and error.startswith(_UNKNOWN_COST_FAILURE)
        _assert_every_call_accounted(store, run_id, _ARM_MODEL)


def test_a_ledger_above_the_evidence_is_refused_not_offset(store: _BillingStore) -> None:
    with _loses_runtime_write_of_call(_LOST_CALL):
        store.fresh()
    run_id = store.run_id()
    ev, rt = open_evidence(store.evidence), open_runtime(store.runtime)
    try:
        with writer_transaction(rt):
            insert_cost_ledger_entry(
                rt,
                CostLedgerWrite(
                    ts="2026-11-01T00:00:00+00:00",
                    run_id=run_id,
                    skill_id=_SKILL_A,
                    model_id=_FROZEN_MODEL,
                    call_kind="subject",
                    input_tok=1,
                    cache_write_tok=0,
                    cache_read_tok=0,
                    output_tok=1,
                    usd=0.5,
                ),
            )
        before = store.runtime_rows(run_id)

        with pytest.raises(ValueError, match="exceeds"):
            reconcile_run_cost(ev, rt, run_id, _FROZEN_MODEL)

        assert store.runtime_rows(run_id) == before
    finally:
        ev.close()
        rt.close()


def _doubles(target: Any, name: str, nth: int) -> Any:
    original = getattr(target, name)
    seen = 0

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        nonlocal seen
        seen += 1
        if seen == nth:
            original(*args, **kwargs)
        return original(*args, **kwargs)

    return patch.object(target, name, wrapper)


class TestLedgerAboveEvidence:
    """A ledger above the evidence writes no negative row and never blocks a run's end."""

    def _min_ledger_usd(self, store: _BillingStore, run_id: str) -> float:
        row = store.runtime_row("SELECT MIN(usd) FROM cost_ledger WHERE run_id = ?", run_id)
        assert row is not None
        return float(row[0])

    def test_completion_still_ends_the_run_and_names_the_discrepancy(
        self, store: _BillingStore
    ) -> None:
        with _doubles(runner_module, "insert_cost_ledger_entry", _LOST_CALL):
            result = store.fresh()

        assert result.exit_code in (0, 2), result.output
        run_id = store.run_id()
        state, error = store.progress(run_id)
        assert state == "completed"
        assert error is not None and "exceeds" in error
        assert self._min_ledger_usd(store, run_id) > 0

    def test_an_abort_still_ends_the_run_and_raises_the_abort(self, store: _BillingStore) -> None:
        with _doubles(runner_module, "insert_cost_ledger_entry", _LOST_CALL):
            result = store.fresh(TestBudgetAbort._CAP)

        assert "per-run budget exhausted" in result.output, result.output
        run_id = store.run_id()
        state, error = store.progress(run_id)
        assert state == "aborted_budget"
        assert error is not None and error.startswith("budget_exhausted;") and "exceeds" in error
        assert self._min_ledger_usd(store, run_id) > 0

    def test_a_resume_refuses_it_before_any_write_or_call(self, store: _BillingStore) -> None:
        with (
            _doubles(runner_module, "insert_cost_ledger_entry", _LOST_CALL),
            _dies(runner_module, "insert_sample", nth=_LOST_CALL + 1),
        ):
            _crashed(store.fresh())
        run_id = store.run_id()
        before = store.runtime_rows(run_id)
        calls = store.billed_calls

        result = store.resume(run_id)

        assert result.exit_code == 1
        assert "Cannot resume" in result.output and "exceeds" in result.output
        assert store.runtime_rows(run_id) == before
        assert store.billed_calls == calls


def test_a_lost_sample_cheaper_than_the_warmup_still_counts_at_the_resume_gate(
    store: _BillingStore,
) -> None:
    """#917's headline case: the resume's first gate must see the lost sample.

    Call 4 opens the second comparison. The cap admits that comparison on the
    spend before call 4, and refuses it once call 4 is counted. Call 4 costs more
    than a cent, so a cent-quantized cap fits between, and less than the warmup.
    """
    lost_call = 4
    store.input_token_overrides[lost_call] = 2500
    before_lost = sum(_call_usd(_FROZEN_MODEL, call) for call in range(lost_call))
    lost = _estimate_usd(_FROZEN_MODEL, 2500, 0, 0, _OUTPUT_TOKENS)
    assert 0.01 < lost < _call_usd(_FROZEN_MODEL, 0)
    projection = 3 * project_call_cost(
        model=_FROZEN_MODEL, estimated_input_tokens=512, estimated_output_tokens=512
    )
    cap_usd = math.ceil((before_lost + projection) * 100) / 100
    assert cap_usd < before_lost + projection + lost
    cap = f"{cap_usd:.2f}"
    with _dies(runner_module, "insert_cost_ledger_entry", nth=lost_call):
        _crashed(store.fresh(cap))
    run_id = store.run_id()
    calls = store.billed_calls

    result = store.resume(run_id, cap)

    assert "per-run budget exhausted" in result.output, result.output
    assert store.billed_calls == calls
    assert store.progress(run_id)[0] == "aborted_budget"
    _assert_every_call_accounted(store, run_id, _FROZEN_MODEL)


def test_a_failed_call_on_resume_ends_the_run_failed_and_reconciled(
    store: _BillingStore,
) -> None:
    with _dies(runner_module, "insert_cost_ledger_entry", nth=_LOST_CALL):
        _crashed(store.fresh())
    run_id = store.run_id()
    store.fail_at = store.billed_calls + 1

    result = store.resume(run_id)

    assert isinstance(result.exception, SubjectCallError), result.output
    state, error = store.progress(run_id)
    assert state == "failed"
    assert error is not None and error.startswith(_UNKNOWN_COST_FAILURE)
    _assert_every_call_accounted(store, run_id, _FROZEN_MODEL)


def test_the_warmup_budget_write_loses_no_concurrent_increment(store: _BillingStore) -> None:
    """A second runtime writer between the warmup's budget read and write keeps its increment.

    The writer tries to take the write lock at that point without waiting. If the
    warmup holds its read and write in one transaction, the writer is refused and
    adds its increment after the run; otherwise it commits at once, and the warmup's
    stale read would overwrite it.
    """
    intrusion = 0.25
    committed: list[bool] = []
    original = update_run_budget_spend

    def concurrent_increment(run_id: str) -> None:
        other = open_db(store.runtime)
        try:
            other.execute("PRAGMA busy_timeout = 0")
            with writer_transaction(other):
                budget = get_run_budget_by_id(other, run_id)
                assert budget is not None
                update_run_budget_spend(
                    other,
                    run_id,
                    tokens_spent_in=budget["tokens_spent_in"],
                    tokens_spent_out=budget["tokens_spent_out"],
                    cache_write_in=budget["cache_write_in"],
                    cache_read_in=budget["cache_read_in"],
                    usd_spent=budget["usd_spent"] + intrusion,
                    last_updated="2026-12-15T00:00:00+00:00",
                )
        finally:
            other.close()

    def warmup_write(conn: sqlite3.Connection, run_id: str, **kwargs: Any) -> None:
        if not committed:
            try:
                concurrent_increment(run_id)
                committed.append(True)
            except sqlite3.OperationalError as exc:
                assert "locked" in str(exc)
                committed.append(False)
        original(conn, run_id, **kwargs)

    with patch.object(runner_module, "update_run_budget_spend", warmup_write):
        result = store.fresh()
    assert result.exit_code in (0, 2), result.output
    assert len(committed) == 1
    run_id = store.run_id()
    if not committed[0]:
        concurrent_increment(run_id)

    warmup = _call_usd(_FROZEN_MODEL, 0)
    assert store.budget_usd(run_id) == pytest.approx(
        store.evidence_usd(run_id) + warmup + intrusion, abs=_EPS
    )
