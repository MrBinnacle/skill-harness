"""Repository functions for evidence.metric_versions (append-only).

Columns (from migrations/evidence/0001_initial.sql):
    metric_id                     TEXT NOT NULL  (composite PK with version)
    version                       TEXT NOT NULL
    implementation_hash           TEXT NOT NULL
    tier                          INTEGER NOT NULL CHECK (1|2|3)
    audited                       INTEGER NOT NULL DEFAULT 0 CHECK (0|1)
    mechanical_validity_test_passed INTEGER NOT NULL DEFAULT 0 CHECK (0|1)
    registered_at                 TEXT NOT NULL
    PRIMARY KEY (metric_id, version)
"""

from __future__ import annotations

import sqlite3
from typing import Any, Literal, NamedTuple

from skill_harness.storage.models import MetricVersionWrite
from skill_harness.storage.transaction import writer_transaction


class UnauditedSuccessorError(RuntimeError):
    """An unaudited metric version would be minted beside an audited one.

    ``metric_versions`` is append-only, so an ``audited=0`` row at
    ``(metric_id, version)`` can never be flipped: ``audit-metric`` refuses that
    version in that store from then on. A store that already holds an audited
    version of the metric therefore has to register the new version with
    ``audit-metric`` BEFORE anything writes evidence under it.
    """


def _store_label(conn: sqlite3.Connection) -> str:
    """The main database's file path in double quotes, or a placeholder if in memory.

    The path goes into a command the operator pastes into a shell, so it is
    quoted: a folder name with a space would otherwise split the argument.
    Double quotes work in POSIX shells, PowerShell and cmd alike.
    """
    for _seq, name, file in conn.execute("PRAGMA database_list"):
        if name == "main" and file:
            escaped = str(file).replace('"', '\\"')
            return f'"{escaped}"'
    return '"<evidence.db>"'


def refuse_unaudited_successor(conn: sqlite3.Connection, metric_id: str, version: str) -> None:
    """Refuse when writing under ``version`` would mint an unaudited row in an audited store.

    Read-only. Passes when ``(metric_id, version)`` is already registered, audited
    or not, and when the store holds no audited version of ``metric_id`` at all:
    a store that was never audited for this metric is exploratory use, and it
    keeps minting ``audited=0`` rows as before.

    :raises UnauditedSuccessorError: the store holds an audited row for
        ``metric_id`` at another version and none at ``version``.
    """
    if get_metric_version(conn, metric_id, version) is not None:
        return
    audited = [
        row[0]
        for row in conn.execute(
            "SELECT version FROM metric_versions "
            "WHERE metric_id = ? AND version != ? AND audited = 1 "
            "ORDER BY registered_at, version",
            (metric_id, version),
        )
    ]
    if not audited:
        return
    raise UnauditedSuccessorError(
        f"this store holds an audited {metric_id!r} at version "
        f"{', '.join(audited)} and none at {version!r}, the version this build writes. "
        f"Writing now would register {version!r} unaudited, and metric_versions is "
        f"append-only: audit-metric would then refuse {version!r} in this store for good. "
        f"Nothing was written. Register the new version first, then run this again "
        f"(one line; the store path is absolute, so it works from any folder):\n"
        f'  skill-harness audit-metric {metric_id} --attest "<why you accept this build>" '
        f"--execute --evidence-db {_store_label(conn)}\n"
        f"For a deliberately unaudited exploratory run, use a store that holds no "
        f"audited version of this metric."
    )


class MetricAuditPlan(NamedTuple):
    """What the audit-metric act would do against this store (read-only plan).

    Single source for the act's eligibility logic (S88 K6): the CLI's dry-run
    prints this plan, and :func:`register_audited_metric` executes it — no
    second copy of the refusal conditions exists.
    """

    action: Literal["register", "already_audited", "restamp"]
    metric_id: str
    version: str
    implementation_hash: str

    # "restamp" (#209): the registered hash no longer matches the live module, but
    # the AST identity digest does -- the edit was commentary or formatting only.
    # The act appends a compensating record rather than refusing forever. The
    # append-only row is untouched; see metric_identity for why nothing is
    # rewritten.


def plan_audited_metric_registration(conn: sqlite3.Connection, metric_id: str) -> MetricAuditPlan:
    """Plan the audit-metric act against this store (read-only; S88 A-double-prime).

    audited=1 attests: a deliberate operator act registered this metric
    implementation, hash-pinned against the shipped module at execution time
    (K3 — operator-attested, hash-pinned registration; NOT independent
    construct-validity review).

    :raises ValueError: metric_id not registered for the act; an audited=0 row
        already occupies (metric_id, version) (append-only — no in-place flip;
        recovery is a fresh-store re-ingest); or the existing audited row's
        hash no longer matches the live module (implementation drift).
    """
    # Function-local imports: ingest.py imports this module at its top level,
    # so the K1-mandated import direction (hash via ingest's own function,
    # never lifted — Path(__file__) must keep binding to ingest.py) has to be
    # deferred to call time to avoid a circular import.
    from skill_harness.storage.repositories.evidence.frozen_cases import (
        PAIRED_FREEZE_BINARY_METRIC_IDS,
    )
    from skill_harness.storage.repositories.evidence.metric_identity import (
        classify_implementation_drift,
    )
    from skill_harness.subject.ingest import (
        ORACLE_METRIC_VERSION,
        _oracle_implementation_hash,
        _oracle_semantic_digest,
    )

    if metric_id not in PAIRED_FREEZE_BINARY_METRIC_IDS:
        raise ValueError(
            f"metric {metric_id!r} is not registered for the audit-metric act "
            f"(conservative first cut: the subject scorers with mechanical-validity "
            f"evidence on this path). Registered metric ids: "
            f"{sorted(PAIRED_FREEZE_BINARY_METRIC_IDS)}."
        )

    live_hash = _oracle_implementation_hash()
    existing = get_metric_version(conn, metric_id, ORACLE_METRIC_VERSION)
    if existing is None:
        return MetricAuditPlan("register", metric_id, ORACLE_METRIC_VERSION, live_hash)

    if existing["audited"] != 1:
        raise ValueError(
            f"({metric_id!r}, {ORACLE_METRIC_VERSION!r}) already exists with audited=0 "
            "and metric_versions is append-only — no in-place flip exists by design. "
            "Recovery: run audit-metric --execute against a fresh store FIRST, then "
            "re-ingest the .eval logs into that fresh store (deterministic and offline)."
        )
    # #209: ask the SECOND question before refusing, exactly as the ingest path
    # does. classify_implementation_drift performs NO writes, which is what lets
    # this planner keep its documented read-only contract; the compensating
    # restamp is appended by the executor.
    #
    # Delegated whole rather than gated behind `existing["implementation_hash"]
    # != live_hash`: that row is append-only and keeps its original hash forever,
    # so after one restamp the two differ permanently while the identity is
    # settled, and the gate turned every later call into a refusal.
    verdict = classify_implementation_drift(
        conn,
        metric_id=metric_id,
        version=ORACLE_METRIC_VERSION,
        recorded_hash=existing["implementation_hash"],
        live_hash=live_hash,
        live_semantic=_oracle_semantic_digest(),
    )
    if verdict.is_current:
        return MetricAuditPlan("already_audited", metric_id, ORACLE_METRIC_VERSION, live_hash)
    if verdict.restampable:
        return MetricAuditPlan("restamp", metric_id, ORACLE_METRIC_VERSION, live_hash)
    raise ValueError(
        f"audited row ({metric_id!r}, {ORACLE_METRIC_VERSION!r}) pins "
        f"implementation_hash {existing['implementation_hash']}, but the live module "
        f"hashes to {live_hash} -- implementation drift. {verdict.reason}"
    )


def register_audited_metric(conn: sqlite3.Connection, metric_id: str) -> dict[str, Any]:
    """Execute the audit-metric act: insert the audited=1 row (S88 A-double-prime).

    Writes the exact row shape ingest would write, except audited=1 (design
    record §4): version = ORACLE_METRIC_VERSION, hash computed live by
    ingest's own ``_oracle_implementation_hash`` (K1), tier=1, mvtp=1
    (§12.1 evidence = the offline mechanical-validity tests, same claim
    ingest's write site makes), registered_at at ms resolution via ingest's
    ``_utcnow_iso`` (K6).

    Idempotent on the hash-MATCH arm: an existing audited row whose hash
    matches the live module is returned as-is (no second row — the PK would
    refuse anyway). All refusal arms raise via the shared plan.

    Returns the (inserted or existing) row as a dict.

    :raises ValueError: any refusal arm of :func:`plan_audited_metric_registration`.
    """
    from skill_harness.storage.repositories.evidence.metric_identity import (
        append_implementation_restamp,
        classify_implementation_drift,
        record_semantic_digest,
    )
    from skill_harness.subject.ingest import _oracle_semantic_digest, _utcnow_iso

    plan = plan_audited_metric_registration(conn, metric_id)
    if plan.action == "register":
        with writer_transaction(conn):
            insert_metric_version(
                conn,
                MetricVersionWrite(
                    metric_id=plan.metric_id,
                    version=plan.version,
                    implementation_hash=plan.implementation_hash,
                    tier=1,
                    audited=1,
                    mechanical_validity_test_passed=1,
                    registered_at=_utcnow_iso(),
                ),
            )
            # #209: give the identity a digest in the same transaction as the row,
            # so it is repairable from registration onward rather than only after
            # a later clean read.
            record_semantic_digest(
                conn,
                metric_id=plan.metric_id,
                version=plan.version,
                implementation_hash=plan.implementation_hash,
                semantic=_oracle_semantic_digest(),
            )
    elif plan.action == "restamp":
        # The planner already established restampability read-only. Re-classify
        # inside the write transaction rather than trusting the plan: between plan
        # and execute another writer may have appended a restamp, and
        # append_implementation_restamp refuses a non-restampable verdict outright.
        with writer_transaction(conn):
            existing = get_metric_version(conn, plan.metric_id, plan.version)
            if existing is not None:
                verdict = classify_implementation_drift(
                    conn,
                    metric_id=plan.metric_id,
                    version=plan.version,
                    recorded_hash=existing["implementation_hash"],
                    live_hash=plan.implementation_hash,
                    live_semantic=_oracle_semantic_digest(),
                )
                if verdict.restampable:
                    append_implementation_restamp(conn, verdict)
    row = get_metric_version(conn, plan.metric_id, plan.version)
    if row is None:  # pragma: no cover — the row was just inserted or found
        raise ValueError(
            f"metric_versions row ({plan.metric_id!r}, {plan.version!r}) vanished mid-act"
        )
    return row


def insert_metric_version(conn: sqlite3.Connection, mv: MetricVersionWrite) -> None:
    """Insert a new metric_version row.

    An ``audited=0`` row is refused when the store already holds an audited
    version of the same metric (:func:`refuse_unaudited_successor`). The check
    sits here so that it covers every writer, inside the writer's transaction.

    :raises UnauditedSuccessorError: see :func:`refuse_unaudited_successor`.
    """
    if mv.audited == 0:
        refuse_unaudited_successor(conn, mv.metric_id, mv.version)
    conn.execute(
        """
        INSERT INTO metric_versions (
            metric_id, version, implementation_hash, tier,
            audited, mechanical_validity_test_passed, registered_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            mv.metric_id,
            mv.version,
            mv.implementation_hash,
            mv.tier,
            mv.audited,
            mv.mechanical_validity_test_passed,
            mv.registered_at,
        ),
    )


def get_metric_version(
    conn: sqlite3.Connection, metric_id: str, version: str
) -> dict[str, Any] | None:
    """Return the metric_version row for (metric_id, version), or None."""
    cur = conn.execute(
        """
        SELECT metric_id, version, implementation_hash, tier,
               audited, mechanical_validity_test_passed, registered_at
        FROM metric_versions WHERE metric_id = ? AND version = ?
        """,
        (metric_id, version),
    )
    row = cur.fetchone()
    if row is None:
        return None
    cols = [d[0] for d in cur.description]
    return dict(zip(cols, row, strict=True))


def list_metric_versions(conn: sqlite3.Connection, metric_id: str) -> list[dict[str, Any]]:
    """Return all versions of a metric, ordered by registered_at (deterministic
    tie-break on version — (metric_id, version) is the PK)."""
    cur = conn.execute(
        """
        SELECT metric_id, version, implementation_hash, tier,
               audited, mechanical_validity_test_passed, registered_at
        FROM metric_versions WHERE metric_id = ? ORDER BY registered_at, version
        """,
        (metric_id,),
    )
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row, strict=True)) for row in cur.fetchall()]


def select_metric_versions_by_tier(conn: sqlite3.Connection, tier: int) -> list[dict[str, Any]]:
    """Return all metric_version rows with a given tier."""
    cur = conn.execute(
        """
        SELECT metric_id, version, implementation_hash, tier,
               audited, mechanical_validity_test_passed, registered_at
        FROM metric_versions WHERE tier = ? ORDER BY metric_id, registered_at, version
        """,
        (tier,),
    )
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row, strict=True)) for row in cur.fetchall()]
