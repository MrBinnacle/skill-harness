from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock

import pytest

from skill_harness.ablation import runner as runner_module
from skill_harness.ablation.arms import ArmSpec
from skill_harness.ablation.subject import (
    OpenAISubjectClient,
    SubjectClient,
    SubjectResponse,
    SubjectResponseRefusedError,
    served_as_requested,
)
from skill_harness.storage.migrations import (
    EVIDENCE_MIGRATIONS_DIR,
    apply_pending,
    discover,
    open_db,
    open_evidence,
)
from skill_harness.storage.repositories.evidence.samples import insert_sample
from tests.ablation.test_call_cost_accounting import (
    _ARM_MODEL,
    _EPS,
    _OUTPUT_TOKENS,
    _BillingStore,
    _call_usd,
    _crashed,
    _dies,
    _input_tokens,
)
from tests.ablation.test_resume_frozen_plan import _FROZEN_MODEL, _SKILL_A

_OTHER_MODEL = "claude-haiku-4-5-20251001"
_ADMISSION_VERSION = 1400


class _ServingStore(_BillingStore):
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

    def rows(self, sql: str) -> list[tuple[Any, ...]]:
        conn = open_db(self.evidence)
        try:
            return [tuple(row) for row in conn.execute(sql).fetchall()]
        finally:
            conn.close()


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
    # The refused call keeps its token counts: the refusal comes after the cost write (#969).
    assert store.runtime_row(
        "SELECT input_tok, output_tok FROM cost_ledger WHERE run_id = ? ORDER BY ledger_id DESC",
        run_id,
    ) == (_input_tokens(call), _OUTPUT_TOKENS)
    samples_usd = sum(_call_usd(requested, c) for c in range(1, call + 1))
    assert abs(store.ledger_usd(run_id) - samples_usd) < _EPS
    assert abs(store.budget_usd(run_id) - store.billed_usd) < _EPS
    state, error = store.progress(run_id)
    assert state == "failed"
    assert error.startswith("subject_response_refused: ")
    assert repr(requested) in error
    assert store.scalar("SELECT completed_at FROM runs WHERE run_id = ?", run_id) is None


@pytest.mark.parametrize(
    "stop_reason",
    [
        "end_turn",
        "stop_sequence",
        "max_tokens",
        "model_context_window_exceeded",
        "refusal",
        "stop",
        "length",
        "content_filter",
    ],
)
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

    store.fresh()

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
        ("gpt-5.5", "gpt-5.5-2026-04-23-mini", False),
    ],
)
def test_served_as_requested(requested: str, served: str, same: bool) -> None:
    assert served_as_requested(requested, served) is same


# ---------------------------------------------------------------------------
# #966: the response facts and the admission decision are part of the sample row.
# ---------------------------------------------------------------------------

_FACTS = "requested_model, served_model, stop_reason, admission"


@pytest.mark.parametrize(("run", "table", "requested", "call"), _WRITERS)
@pytest.mark.parametrize(
    ("planted", "served", "stop_reason"),
    [
        pytest.param({"model": _OTHER_MODEL}, _OTHER_MODEL, "end_turn", id="other-model"),
        pytest.param({"model": None}, None, "end_turn", id="no-model"),
        pytest.param({"stop_reason": None}, "REQUESTED", None, id="no-stop-reason"),
        pytest.param({"stop_reason": "added_later"}, "REQUESTED", "added_later", id="unrecognised"),
    ],
)
def test_a_refused_row_carries_its_own_facts_and_its_refusal(
    store: _ServingStore,
    run: Callable[[_ServingStore], BaseException | None],
    table: str,
    requested: str,
    call: int,
    planted: dict[str, Any],
    served: str | None,
    stop_reason: str | None,
) -> None:
    store.planted[call] = planted

    assert isinstance(run(store), SubjectResponseRefusedError)

    rows = store.rows(f"SELECT {_FACTS} FROM {table} ORDER BY rowid")
    assert len(rows) == call
    assert rows[-1] == (
        requested,
        requested if served == "REQUESTED" else served,
        stop_reason,
        "refused",
    )
    assert [row[3] for row in rows[:-1]] == ["admitted"] * (call - 1)


def test_an_admitted_row_keeps_the_served_model_as_the_provider_reported_it(
    store: _ServingStore,
) -> None:
    dated = f"{_ARM_MODEL}-20260217"
    store.every_call = {"stop_reason": "max_tokens", "model": dated}

    assert _run_arms(store) is None

    assert store.rows(f"SELECT DISTINCT {_FACTS} FROM arm_samples") == [
        (_ARM_MODEL, dated, "max_tokens", "admitted")
    ]
    assert store.scalar("SELECT DISTINCT subject_model FROM arm_samples") == _ARM_MODEL


@pytest.mark.parametrize("call", [1, 2, 3])
@pytest.mark.parametrize(
    "planted",
    [
        pytest.param({"stop_reason": None}, id="no-stop-reason"),
        pytest.param({"stop_reason": "added_later"}, id="unrecognised-stop-reason"),
    ],
)
def test_a_crash_before_the_refusal_cannot_turn_it_into_an_accepted_sample(
    store: _ServingStore, call: int, planted: dict[str, Any]
) -> None:
    """#968 review, check 7: evidence commits, the process dies, the run resumes."""
    store.planted[call] = planted
    with _dies(runner_module, "insert_cost_ledger_entry", nth=call):
        _crashed(store.fresh())
    run_id = store.run_id()
    assert store.progress(run_id)[0] == "running"
    assert store.evidence_rows(run_id) == call
    calls_before = store.billed_calls

    result = store.resume(run_id)

    assert isinstance(result.exception, SubjectResponseRefusedError), result.output
    assert store.billed_calls == calls_before
    state, error = store.progress(run_id)
    assert state == "failed"
    assert error.startswith("subject_response_refused: ")
    assert store.scalar("SELECT COUNT(*) FROM oracle_verdicts WHERE run_id = ?", run_id) == 0
    assert store.scalar("SELECT completed_at FROM runs WHERE run_id = ?", run_id) is None
    assert abs(store.ledger_usd(run_id) - store.evidence_usd(run_id)) < _EPS
    assert abs(store.budget_usd(run_id) - store.billed_usd) < _EPS


@pytest.mark.parametrize("call", [1, 2, 3])
@pytest.mark.parametrize("served", [_OTHER_MODEL, None], ids=["other-model", "no-model"])
def test_a_crash_before_another_models_refusal_still_cannot_complete(
    store: _ServingStore, call: int, served: str | None
) -> None:
    """The CLI's own pooled-model check refuses this resume before the runner starts."""
    store.planted[call] = {"model": served}
    with _dies(runner_module, "insert_cost_ledger_entry", nth=call):
        _crashed(store.fresh())
    run_id = store.run_id()
    calls_before = store.billed_calls

    result = store.resume(run_id)

    assert result.exit_code == 1, result.output
    assert store.billed_calls == calls_before
    assert store.scalar("SELECT COUNT(*) FROM oracle_verdicts WHERE run_id = ?", run_id) == 0
    assert store.scalar("SELECT completed_at FROM runs WHERE run_id = ?", run_id) is None
    assert store.rows("SELECT admission FROM samples ORDER BY rowid")[-1] == ("refused",)


def test_a_crash_after_an_admitted_sample_still_resumes_to_completion(
    store: _ServingStore,
) -> None:
    with _dies(runner_module, "insert_cost_ledger_entry", nth=2):
        _crashed(store.fresh())
    run_id = store.run_id()

    result = store.resume(run_id)

    assert result.exit_code in (0, 2), result.output
    assert store.progress(run_id) == ("completed", None)
    assert store.scalar("SELECT COUNT(*) FROM samples WHERE admission IS NOT 'admitted'") == 0


def test_a_resume_neither_refuses_nor_rejudges_rows_that_carry_no_admission(
    store: _ServingStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rows from before the migration: their facts were not captured, and stay so."""
    insert = insert_sample
    unknown = {
        "requested_model": None,
        "served_model": None,
        "stop_reason": None,
        "admission": None,
    }
    monkeypatch.setattr(
        runner_module,
        "insert_sample",
        lambda conn, sample: insert(conn, sample.model_copy(update=unknown)),
    )
    with _dies(runner_module, "insert_cost_ledger_entry", nth=2):
        _crashed(store.fresh())
    run_id = store.run_id()
    monkeypatch.undo()

    result = store.resume(run_id)

    assert result.exit_code in (0, 2), result.output
    assert store.progress(run_id) == ("completed", None)
    assert store.rows("SELECT DISTINCT admission FROM samples ORDER BY rowid LIMIT 2") == [
        (None,),
        ("admitted",),
    ]


_LEGACY_ROW = (
    "INSERT INTO {table} (sample_id, run_id, {key}, sample_index, subject_model, "
    "output_text, output_sha256, sampled_at, usd) VALUES ('s1', 'r1', {value}, 0, 'm', "
    "'out', 'sha', '2026-12-01T00:00:00Z', 0.25)"
)


def test_rows_written_before_the_migration_stay_unknown(tmp_path: Any) -> None:
    migrations = discover(EVIDENCE_MIGRATIONS_DIR)
    before = [m for m in migrations if m.version < _ADMISSION_VERSION]
    assert _ADMISSION_VERSION in {m.version for m in migrations}
    conn = open_db(tmp_path / "evidence.db")
    try:
        apply_pending(conn, before)
        conn.execute(
            "INSERT INTO skills (skill_id, name, source_path, source_sha256) "
            "VALUES ('sk1', 'skill', '/tmp/s.md', ?)",
            ("a" * 64,),
        )
        conn.execute(
            "INSERT INTO clauses (clause_id, skill_id, clause_index, rendering_index, "
            "clause_text, axis, comparator, oracle_tier) "
            "VALUES ('cl1', 'sk1', 0, 0, 'Do X.', 'verbosity', 'decrease', 1)"
        )
        conn.execute(
            "INSERT INTO runs (run_id, skill_id, run_kind, config_json, started_at) "
            "VALUES ('r1', 'sk1', 'ablation', '{}', '2026-12-01T00:00:00Z')"
        )
        conn.execute(
            _LEGACY_ROW.format(table="samples", key="clause_id, condition", value="'cl1', 'full'")
        )
        conn.execute(_LEGACY_ROW.format(table="arm_samples", key="arm", value="'treated'"))

        apply_pending(conn, migrations)

        for table in ("samples", "arm_samples"):
            assert conn.execute(f"SELECT {_FACTS}, subject_model, usd FROM {table}").fetchall() == [
                (None, None, None, None, "m", 0.25)
            ]
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(f"UPDATE {table} SET admission = 'admitted'")
    finally:
        conn.close()


@pytest.mark.parametrize("table", ["samples", "arm_samples"])
def test_the_schema_refuses_an_admission_it_does_not_define(tmp_path: Any, table: str) -> None:
    conn = open_evidence(tmp_path / "evidence.db")
    try:
        sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
        ).fetchone()[0]
        assert "admission IN ('admitted', 'refused')" in sql
    finally:
        conn.close()


def test_a_refused_row_of_another_run_does_not_end_this_run(store: _ServingStore) -> None:
    with _dies(runner_module, "insert_cost_ledger_entry", nth=2):
        _crashed(store.fresh())
    run_id = store.run_id()
    conn = open_evidence(store.evidence)
    try:
        conn.execute(
            "INSERT INTO runs (run_id, skill_id, run_kind, config_json, started_at) "
            "SELECT 'other-run', skill_id, run_kind, config_json, started_at FROM runs"
        )
        conn.execute(
            "INSERT INTO samples (sample_id, run_id, clause_id, condition, subject_model, "
            "output_text, output_sha256, sampled_at, sample_index, admission) "
            "SELECT 'other-sample', 'other-run', clause_id, condition, subject_model, "
            "output_text, output_sha256, sampled_at, sample_index, 'refused' "
            "FROM samples LIMIT 1"
        )
    finally:
        conn.close()

    result = store.resume(run_id)

    assert result.exit_code in (0, 2), result.output
    assert store.progress(run_id) == ("completed", None)


@pytest.mark.parametrize(
    ("reported", "raw", "normalised"),
    [("end_turn", "end_turn", "end_turn"), (None, None, "unknown"), ("", None, "unknown")],
)
def test_the_anthropic_client_keeps_the_stop_reason_as_reported(
    store: _ServingStore, reported: str | None, raw: str | None, normalised: str
) -> None:
    store.every_call = {"stop_reason": reported}

    response = store.make_client(_ARM_MODEL).call(system_blocks=[], user_message="task")

    assert (response.raw_stop_reason, response.stop_reason) == (raw, normalised)
    assert response.reported_stop_reason == raw


@pytest.mark.parametrize(
    ("reported", "raw", "normalised"),
    [("length", "length", "length"), (None, None, "unknown"), ("", None, "unknown")],
)
def test_the_openai_client_keeps_the_stop_reason_as_reported(
    reported: str | None, raw: str | None, normalised: str
) -> None:
    sdk = MagicMock()
    completion = MagicMock()
    completion.choices = [MagicMock(finish_reason=reported)]
    completion.choices[0].message.content = "text"
    completion.model = "gpt-5.5"
    completion.usage.prompt_tokens = 10
    completion.usage.completion_tokens = 5
    completion.usage.prompt_tokens_details.cached_tokens = 0
    completion.usage.cost = None
    sdk.chat.completions.create.return_value = completion

    response = OpenAISubjectClient(client=sdk, model="gpt-5.5").call(
        system_blocks=[], user_message="task"
    )

    assert (response.raw_stop_reason, response.stop_reason) == (raw, normalised)
    assert response.reported_stop_reason == raw


def test_a_response_built_without_the_raw_value_reads_unknown_as_none_reported() -> None:
    def response(stop_reason: str) -> SubjectResponse:
        return SubjectResponse(
            output_text="",
            input_tokens=0,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
            output_tokens=0,
            usd=0.0,
            model="m",
            stop_reason=stop_reason,
        )

    assert response("unknown").reported_stop_reason is None
    assert response("stop").reported_stop_reason == "stop"
