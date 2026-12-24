"""Repository functions for launched paired epochs and their settlements (#966).

Both tables are append-only (migration 1500). An attempt without a settlement was
launched and its ending is unknown.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, Literal

from skill_harness.subject.paired_eligibility import (
    EpochAssessment,
    EpochFacts,
    PairedEligibilityRule,
    UnmeasurableReason,
)

__all__ = [
    "insert_attempt",
    "list_attempts",
    "rule_to_json",
    "settle_attempt",
    "settled_facts",
]

_FACT_COLUMNS = (
    "score",
    "termination",
    "stop_reason",
    "input_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "output_tokens",
    "usd",
)


def rule_to_json(rule: PairedEligibilityRule) -> str:
    return json.dumps(rule.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))


def insert_attempt(
    conn: sqlite3.Connection,
    *,
    study_id: str,
    lane: Literal["pi", "inspect"],
    skill_name: str,
    condition: Literal["full", "null"],
    epoch: int,
    planned_pairs: int,
    requested_model: str,
    rule: PairedEligibilityRule,
    stage: Literal["launch", "ingest"],
    apparatus_sha256: str | None = None,
) -> None:
    """Record one epoch. ``stage='launch'`` must be committed before it launches."""
    conn.execute(
        """
        INSERT INTO paired_attempts (
            attempt_id, study_id, lane, skill_name, condition, epoch, planned_pairs,
            requested_model, rule_json, apparatus_sha256, recorded_at_stage, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            str(uuid.uuid4()),
            study_id,
            lane,
            skill_name,
            condition,
            epoch,
            planned_pairs,
            requested_model,
            rule_to_json(rule),
            apparatus_sha256,
            stage,
            datetime.now(UTC).isoformat(),
        ),
    )


def settle_attempt(
    conn: sqlite3.Connection,
    *,
    study_id: str,
    assessment: EpochAssessment,
    settled_by: Literal["run", "recovery"],
) -> None:
    """Record how a launched epoch ended.

    :raises ValueError: the epoch has no attempt row.
    :raises sqlite3.IntegrityError: the attempt is already settled.
    """
    facts = assessment.facts
    row = conn.execute(
        "SELECT attempt_id FROM paired_attempts WHERE study_id = ? AND condition = ? AND epoch = ?",
        (study_id, facts.condition, facts.epoch),
    ).fetchone()
    if row is None:
        raise ValueError(
            f"study {study_id!r} has no attempt for {facts.condition} epoch {facts.epoch}"
        )
    conn.execute(
        f"""
        INSERT INTO paired_attempt_settlements (
            attempt_id, settled_by, settled_at, outcome, unmeasurable_reason, detail,
            model_identity, eligible, served_models_json, {", ".join(_FACT_COLUMNS)}
        ) VALUES ({", ".join("?" * (9 + len(_FACT_COLUMNS)))})
        """,  # noqa: S608 -- column names are module constants
        (
            row[0],
            settled_by,
            datetime.now(UTC).isoformat(),
            "valid" if assessment.unmeasurable is None else "unmeasurable",
            assessment.unmeasurable,
            facts.detail,
            assessment.identity,
            int(assessment.eligible),
            json.dumps(facts.served_models),
            *(getattr(facts, name) for name in _FACT_COLUMNS),
        ),
    )


def list_attempts(conn: sqlite3.Connection, study_id: str | None = None) -> list[dict[str, Any]]:
    """Attempts joined to their settlements; settlement columns are None when unsettled."""
    where, params = ("WHERE a.study_id = ?", (study_id,)) if study_id is not None else ("", ())
    cur = conn.execute(
        f"""
        SELECT a.study_id, a.lane, a.skill_name, a.condition, a.epoch, a.planned_pairs,
               a.requested_model, a.rule_json, a.apparatus_sha256,
               a.recorded_at_stage, a.recorded_at,
               s.settled_by, s.outcome, s.unmeasurable_reason, s.detail, s.model_identity,
               s.eligible, s.served_models_json, {", ".join("s." + c for c in _FACT_COLUMNS)}
        FROM paired_attempts a
        LEFT JOIN paired_attempt_settlements s USING (attempt_id)
        {where}
        ORDER BY a.study_id, a.epoch, a.condition
        """,  # noqa: S608 -- column names are module constants
        params,
    )
    names = [column[0] for column in cur.description]
    return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]


def settled_facts(rows: Iterable[dict[str, Any]]) -> list[EpochFacts]:
    """The stored facts of settled attempts, as the rule reads them."""
    return [
        EpochFacts(
            condition=row["condition"],
            epoch=row["epoch"],
            failure=(
                UnmeasurableReason(row["unmeasurable_reason"])
                if row["unmeasurable_reason"] is not None
                else None
            ),
            detail=row["detail"],
            served_models=tuple(json.loads(row["served_models_json"])),
            **{name: row[name] for name in _FACT_COLUMNS},
        )
        for row in rows
        if row["outcome"] is not None
    ]
