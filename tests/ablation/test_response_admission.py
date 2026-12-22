"""A subject response from another model, or with an unknown completion, ends the run.

The call was billed and its output exists, so both are recorded first. The run then
fails before any verdict uses the response. Truncated and refused responses are
outcomes, so they stay in the run.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock

import pytest

from skill_harness.ablation.arms import ArmSpec
from skill_harness.ablation.subject import (
    OUTCOME_STOP_REASONS,
    SubjectClient,
    SubjectResponseRefusedError,
    served_as_requested,
)
from tests.ablation.test_call_cost_accounting import (
    _ARM_MODEL,
    _EPS,
    _BillingStore,
    _call_usd,
)
from tests.ablation.test_resume_frozen_plan import _FROZEN_MODEL, _SKILL_A

_OTHER_MODEL = "claude-haiku-4-5-20251001"


class _ServingStore(_BillingStore):
    """The billing store, with one call's returned model or stop reason replaced."""

    def __init__(self, root: Any) -> None:
        super().__init__(root)
        self.planted: dict[int, dict[str, Any]] = {}
        self.every_call: dict[str, Any] = {}

    def make_client(self, model: str) -> SubjectClient:
        client = super().make_client(model)
        create = client._client.messages.create
        bill = create.side_effect  # type: ignore[attr-defined]

        def serve(**kwargs: Any) -> MagicMock:
            call = self.billed_calls
            response: MagicMock = bill(**kwargs)
            for name, value in {**self.every_call, **self.planted.get(call, {})}.items():
                setattr(response, name, value)
            return response

        create.side_effect = serve  # type: ignore[attr-defined]
        return client


@pytest.fixture()
def store(tmp_path: Any) -> _ServingStore:
    return _ServingStore(tmp_path)


def _run_arms(store: _ServingStore) -> BaseException | None:
    runner = store.arms_runner()
    try:
        runner.run_arms(
            skill_id=_SKILL_A,
            arms=[ArmSpec(name="treated", body_texts=("Be terse.",)), ArmSpec(name="null")],
            user_message="Do the task.",
            samples_per_arm=2,
            max_usd=5.0,
        )
    except SubjectResponseRefusedError as exc:
        return exc
    finally:
        runner._evidence.close()
        runner._runtime.close()
    return None


def _run_clauses(store: _ServingStore) -> BaseException | None:
    return store.fresh().exception


# Call 0 is the warmup; calls 1 to 3 are the first Full, Ablated and Null samples.
_WRITERS = [
    pytest.param(_run_arms, "arm_samples", _ARM_MODEL, 1, id="arm"),
    pytest.param(_run_clauses, "samples", _FROZEN_MODEL, 1, id="full"),
    pytest.param(_run_clauses, "samples", _FROZEN_MODEL, 2, id="ablated"),
    pytest.param(_run_clauses, "samples", _FROZEN_MODEL, 3, id="null"),
]


@pytest.mark.parametrize(("run", "table", "requested", "call"), _WRITERS)
@pytest.mark.parametrize(
    ("planted", "recorded_model"),
    [
        pytest.param({"model": _OTHER_MODEL}, _OTHER_MODEL, id="other-model"),
        pytest.param({"model": None}, "unknown", id="no-model"),
        pytest.param({"stop_reason": None}, None, id="no-stop-reason"),
        pytest.param({"stop_reason": "added_later"}, None, id="unrecognised-stop-reason"),
    ],
)
def test_refused_response_is_recorded_and_charged_then_ends_the_run(
    store: _ServingStore,
    run: Callable[[_ServingStore], BaseException | None],
    table: str,
    requested: str,
    call: int,
    planted: dict[str, Any],
    recorded_model: str | None,
) -> None:
    store.planted[call] = planted

    assert isinstance(run(store), SubjectResponseRefusedError)

    run_id = store.run_id()
    assert store.billed_calls == call + 1
    assert store.evidence_rows(run_id) == call
    stored = store.scalar(
        f"SELECT subject_model FROM {table} WHERE run_id = ? ORDER BY rowid DESC LIMIT 1",
        run_id,
    )
    assert stored == (recorded_model or requested)
    assert store.scalar("SELECT COUNT(*) FROM oracle_verdicts WHERE run_id = ?", run_id) == 0
    samples_usd = sum(_call_usd(requested, c) for c in range(1, call + 1))
    assert abs(store.ledger_usd(run_id) - samples_usd) < _EPS
    assert abs(store.budget_usd(run_id) - store.billed_usd) < _EPS
    state, error = store.progress(run_id)
    assert state == "failed"
    assert error.startswith("subject_response_refused: ")
    assert repr(requested) in error
    assert store.scalar("SELECT completed_at FROM runs WHERE run_id = ?", run_id) is None


@pytest.mark.parametrize("stop_reason", sorted(OUTCOME_STOP_REASONS))
def test_outcome_stop_reasons_stay_in_an_arm_run(store: _ServingStore, stop_reason: str) -> None:
    store.every_call = {"stop_reason": stop_reason, "model": f"{_ARM_MODEL}-20260217"}

    assert _run_arms(store) is None

    run_id = store.run_id()
    assert store.progress(run_id) == ("completed", None)
    assert store.evidence_rows(run_id) == 4
    assert store.scalar("SELECT DISTINCT subject_model FROM arm_samples") == _ARM_MODEL


@pytest.mark.parametrize("stop_reason", ["end_turn", "max_tokens"])
def test_outcome_stop_reasons_reach_a_clause_verdict(
    store: _ServingStore, stop_reason: str
) -> None:
    store.every_call = {"stop_reason": stop_reason}

    assert _run_clauses(store) is None

    run_id = store.run_id()
    assert store.progress(run_id) == ("completed", None)
    assert store.evidence_rows(run_id) == store.billed_calls - 1
    assert store.scalar("SELECT COUNT(*) FROM oracle_verdicts WHERE run_id = ?", run_id) > 0
    assert store.scalar("SELECT DISTINCT subject_model FROM samples") == _FROZEN_MODEL


@pytest.mark.parametrize(
    ("requested", "served", "same"),
    [
        ("claude-sonnet-5", "claude-sonnet-5", True),
        ("claude-haiku-4-5", "claude-haiku-4-5-20251001", True),
        ("gpt-5.5", "gpt-5.5-2026-04-23", True),
        ("anthropic/claude-sonnet-5", "anthropic/claude-sonnet-5-20260630", True),
        ("anthropic/claude-sonnet-5", "claude-sonnet-5", True),
        ("anthropic/claude-opus-4-7", "anthropic/claude-4.7-opus-20260416", True),
        ("claude-haiku-4-5-20251001", "claude-haiku-4-5-20251001", True),
        ("claude-haiku-4-5-20251001", "claude-haiku-4-5-20260101", False),
        ("claude-haiku-4-5-20251001", "claude-haiku-4-5", False),
        ("claude-opus-5", "claude-opus-5-5", False),
        ("claude-opus-5", "claude-sonnet-5", False),
        ("gpt-5.4", "gpt-4.5", False),
        ("gpt-5.4", "gpt-5.4-mini", False),
        ("claude-sonnet-5", "", False),
    ],
)
def test_served_as_requested(requested: str, served: str, same: bool) -> None:
    assert served_as_requested(requested, served) is same
