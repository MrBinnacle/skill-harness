"""Cost reconciler for ablation runs (A41).

Design (A41):
- Per-call token/usd is written onto evidence.samples rows inside the evidence
  transaction (synchronous=FULL). This makes spend durable at power loss.
- runtime.cost_ledger is a PROJECTION written in a separate runtime transaction.
  If a crash occurs between the evidence commit and the runtime commit, the
  cost_ledger will be missing some entries.
- The reconciler detects this gap: sum(evidence usd WHERE run_id=X)
  vs sum(cost_ledger.usd WHERE run_id=X). A positive gap is back-filled into
  the ledger and run_budget together; a negative gap is refused, never offset.

This module contains ONLY pure computation + storage access (no API calls).
The runner reconciles at resume entry and inside the transaction that ends a
run (completed, aborted_budget, failed).
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from typing import Any

from skill_harness.storage.models import CostLedgerWrite
from skill_harness.storage.repositories.evidence.runs import get_run_by_id
from skill_harness.storage.repositories.runtime.cost_ledger import (
    insert_cost_ledger_entry,
)
from skill_harness.storage.repositories.runtime.run_budget import (
    get_run_budget_by_id,
    update_run_budget_spend,
)
from skill_harness.storage.transaction import writer_transaction

# ---------------------------------------------------------------------------
# Reconciliation logic
# ---------------------------------------------------------------------------


def get_evidence_cost_sum(evidence_conn: sqlite3.Connection, run_id: str) -> float:
    """Sum usd from evidence for a given run_id (A41 primary source).

    Evidence is authoritative for clause-keyed runs (samples.usd) and for
    declared-arm runs (arm_samples.usd, migration 1200, #554); both tables sum
    into this figure so a declared-arm run's ledger stays reconcilable.

    :param evidence_conn: Open evidence DB connection.
    :param run_id: Run to sum costs for.
    :returns: Sum of per-call USD costs from evidence (source of truth).
    """
    cur = evidence_conn.execute(
        "SELECT COALESCE(SUM(usd), 0.0) FROM ("
        "SELECT usd FROM samples WHERE run_id = ? AND usd IS NOT NULL "
        "UNION ALL "
        "SELECT usd FROM arm_samples WHERE run_id = ? AND usd IS NOT NULL)",
        (run_id, run_id),
    )
    row = cur.fetchone()
    return float(row[0]) if row else 0.0


def get_ledger_cost_sum(runtime_conn: sqlite3.Connection, run_id: str) -> float:
    """Sum usd from runtime.cost_ledger for a given run_id (projection).

    :param runtime_conn: Open runtime DB connection.
    :param run_id: Run to sum costs for.
    :returns: Sum of USD costs from the ledger projection.
    """
    cur = runtime_conn.execute(
        "SELECT COALESCE(SUM(usd), 0.0) FROM cost_ledger WHERE run_id = ?",
        (run_id,),
    )
    row = cur.fetchone()
    return float(row[0]) if row else 0.0


class LedgerExceedsEvidenceError(ValueError):
    """The ledger holds more cost than the evidence for a run; nothing is offset."""

    def __init__(self, run_id: str, evidence_usd: float, ledger_usd: float) -> None:
        super().__init__(
            f"cost_ledger for run {run_id!r} records ${ledger_usd:.6f}, which exceeds the "
            f"${evidence_usd:.6f} in evidence. A negative row would erase recorded cost, so "
            "the reconcile wrote nothing."
        )


def reconcile_run_cost(
    evidence_conn: sqlite3.Connection,
    runtime_conn: sqlite3.Connection,
    run_id: str,
    model_id: str,
    *,
    tolerance: float = 1e-6,
) -> bool:
    """Back-fill runtime accounting to the evidence in one runtime transaction (A41).

    See :func:`reconcile_run_cost_in_transaction`. It never calls a provider,
    never writes evidence and never changes ``run_progress``.
    """
    with writer_transaction(runtime_conn):
        return reconcile_run_cost_in_transaction(
            evidence_conn, runtime_conn, run_id, model_id, tolerance=tolerance
        )


def reconcile_run_cost_in_transaction(
    evidence_conn: sqlite3.Connection,
    runtime_conn: sqlite3.Connection,
    run_id: str,
    model_id: str,
    *,
    tolerance: float = 1e-6,
) -> bool:
    """Back-fill runtime accounting to the evidence; the caller holds the runtime transaction.

    1. ``gap = SUM(evidence usd) - SUM(cost_ledger.usd)`` for the run.
    2. ``gap > tolerance``: insert one catch-up ledger row of ``gap`` and add ``gap``
       to ``run_budget.usd_spent``. Both are in the caller's transaction, so a
       crash leaves neither.
    3. ``gap < -tolerance``: raise :class:`LedgerExceedsEvidenceError`. No negative
       row is written.
    4. ``run_budget.usd_spent`` never stays below the evidence sum. That floor covers
       a run written before the ledger and budget shared a transaction, whose ledger
       row committed without its budget increment.

    Idempotent: once the gap is closed, a second call writes nothing.

    :returns: True if a catch-up ledger row was written.
    """
    evidence_total = get_evidence_cost_sum(evidence_conn, run_id)
    ledger_total = get_ledger_cost_sum(runtime_conn, run_id)
    gap = evidence_total - ledger_total
    if gap < -tolerance:
        raise LedgerExceedsEvidenceError(run_id, evidence_total, ledger_total)
    backfill = gap > tolerance

    now = datetime.now(UTC).isoformat()
    if backfill:
        run = get_run_by_id(evidence_conn, run_id)
        insert_cost_ledger_entry(
            runtime_conn,
            CostLedgerWrite(
                ts=now,
                run_id=run_id,
                skill_id=run["skill_id"] if run is not None else None,
                model_id=model_id,
                call_kind="subject",  # cost_ledger.call_kind CHECK (subject|judge)
                input_tok=0,  # tokens already recorded per-sample in evidence
                cache_write_tok=0,
                cache_read_tok=0,
                output_tok=0,
                usd=gap,
            ),
        )

    budget = get_run_budget_by_id(runtime_conn, run_id)
    if budget is None:
        return backfill
    spent = max(budget["usd_spent"] + max(gap, 0.0), evidence_total)
    if spent > budget["usd_spent"]:
        update_run_budget_spend(
            runtime_conn,
            run_id,
            tokens_spent_in=budget["tokens_spent_in"],
            tokens_spent_out=budget["tokens_spent_out"],
            cache_write_in=budget["cache_write_in"],
            cache_read_in=budget["cache_read_in"],
            usd_spent=spent,
            last_updated=now,
        )
    return backfill


def get_run_samples_with_cost(
    evidence_conn: sqlite3.Connection, run_id: str
) -> list[dict[str, Any]]:
    """Return all sample rows with cost data for a run (A41 re-derivability).

    :param evidence_conn: Open evidence DB connection.
    :param run_id: Run to query.
    :returns: List of sample dicts with cost columns.
    """
    cur = evidence_conn.execute(
        """
        SELECT sample_id, run_id, clause_id, condition, sample_index,
               input_tokens, cache_read_input_tokens, cache_creation_input_tokens,
               output_tokens, usd
        FROM samples
        WHERE run_id = ? AND usd IS NOT NULL
        ORDER BY sampled_at, sample_id
        """,
        (run_id,),
    )
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row, strict=True)) for row in cur.fetchall()]
