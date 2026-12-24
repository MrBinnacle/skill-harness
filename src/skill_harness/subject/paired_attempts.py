"""The durable record of launched paired epochs, for the Inspect lane (#966).

Skill Harness does not start the Inspect runs itself, so the caller records the
launch with :func:`record_inspect_launch` right before it starts the eval.
Ingest then settles every epoch from the logs. A study whose launch was not
recorded is still settled, and its rows say they were recorded at ingest.

The Pi lane starts its own epochs and records them in ``subject/pi/runner.py``.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from typing import Any

from skill_harness.storage.repositories.evidence.paired_attempts import (
    insert_attempt,
    list_attempts,
    rule_to_json,
    settle_attempt,
)
from skill_harness.storage.transaction import writer_transaction
from skill_harness.subject.ingest import (
    PairedLogMismatchError,
    ParsedEvalLog,
    UnmeasurableEpoch,
    _derived_run_id,
    paired_epoch_facts,
)
from skill_harness.subject.paired_eligibility import (
    ARMS,
    EpochAssessment,
    EpochFacts,
    UnmeasurableReason,
    assess_epoch,
    rule_from_mapping,
)
from skill_harness.subject.paired_launch import PairedRunnerConfig

__all__ = ["record_inspect_launch", "settle_inspect_study"]


def record_inspect_launch(conn: sqlite3.Connection, config: PairedRunnerConfig) -> None:
    """Record every epoch a preflighted run is about to launch. Call it before the eval.

    :raises ValueError: the config registers no study or no eligibility rule.
    :raises sqlite3.IntegrityError: this study was already recorded.
    """
    if config.study_id is None or config.eligibility is None:
        raise ValueError("the runner config registers no study_id and eligibility rule")
    rule = rule_from_mapping(config.eligibility)
    with writer_transaction(conn):
        # Inspect numbers epochs from 1.
        for epoch in range(1, config.n_pairs + 1):
            for condition in ARMS:
                insert_attempt(
                    conn,
                    study_id=config.study_id,
                    lane="inspect",
                    skill_name=config.skill_id,
                    condition=condition,
                    epoch=epoch,
                    planned_pairs=config.n_pairs,
                    requested_model=config.model,
                    rule=rule,
                    stage="launch",
                )


def _restates(row: Mapping[str, Any], assessment: EpochAssessment) -> bool:
    """Whether a log reports the ending already settled. ``detail`` may name a path."""
    facts = assessment.facts
    return (
        row["unmeasurable_reason"] == assessment.unmeasurable
        and row["model_identity"] == assessment.identity
        and json.loads(row["served_models_json"]) == list(facts.served_models)
        and all(
            row[name] == getattr(facts, name) for name in ("score", "stop_reason", "termination")
        )
    )


def settle_inspect_study(
    conn: sqlite3.Connection,
    *,
    full: ParsedEvalLog,
    null: ParsedEvalLog,
    runner_config: Mapping[str, Any],
) -> tuple[ParsedEvalLog, ParsedEvalLog]:
    """Store how every epoch in both logs ended, then return the logs to ingest.

    An epoch that was launched and is absent from a finished log is settled as
    interrupted and added to that log, so its pair is excluded and counted. When
    a log did not finish, its absent epochs stay unsettled.

    :raises PairedLogMismatchError: the rule changed after launch, or a log gives
        an already settled epoch a different ending. Running an epoch again does
        not replace its first attempt.
    """
    rule = rule_from_mapping(runner_config["eligibility"])
    study_id = str(
        runner_config.get("study_id") or f"inspect:{_derived_run_id(full.task_id, null.task_id)}"
    )
    recorded = {(r["condition"], r["epoch"]): r for r in list_attempts(conn, study_id)}
    if any(row["rule_json"] != rule_to_json(rule) for row in recorded.values()):
        raise PairedLogMismatchError(
            f"study {study_id!r} was launched under a different eligibility rule; a rule "
            f"cannot change after launch"
        )

    logs = {"full": full, "null": null}
    for condition in ARMS:
        log = logs[condition]
        if log.status != "success":
            continue
        seen = {s.epoch for s in log.samples} | {u.facts.epoch for u in log.unmeasurable}
        lost = tuple(
            UnmeasurableEpoch(
                facts=EpochFacts(
                    condition=condition,
                    epoch=epoch,
                    failure=UnmeasurableReason.INTERRUPTED,
                    detail="launched, and absent from the finished log",
                )
            )
            for arm, epoch in sorted(recorded)
            if arm == condition and epoch not in seen
        )
        if lost:
            logs[condition] = log.model_copy(update={"unmeasurable": (*log.unmeasurable, *lost)})

    with writer_transaction(conn):
        for facts in paired_epoch_facts(logs["full"], logs["null"]):
            assessment = assess_epoch(facts, rule)
            row = recorded.get((facts.condition, facts.epoch))
            if row is None:
                samples = (*full.samples, *null.samples)
                insert_attempt(
                    conn,
                    study_id=study_id,
                    lane="inspect",
                    skill_name=samples[0].skill_name if samples else "unknown",
                    condition=facts.condition,
                    epoch=facts.epoch,
                    planned_pairs=int(
                        runner_config.get("n_pairs")
                        or len({f.epoch for f in paired_epoch_facts(full, null)})
                    ),
                    requested_model=str(runner_config.get("model") or rule.served_model),
                    rule=rule,
                    stage="ingest",
                )
            elif row["outcome"] is not None:
                if not _restates(row, assessment):
                    raise PairedLogMismatchError(
                        f"{facts.condition} epoch {facts.epoch} of study {study_id!r} is already "
                        f"settled with a different ending; a second attempt does not replace "
                        f"the first"
                    )
                continue
            settle_attempt(conn, study_id=study_id, assessment=assessment, settled_by="run")
    return logs["full"], logs["null"]
