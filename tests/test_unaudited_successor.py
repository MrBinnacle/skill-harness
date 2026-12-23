"""An audited store must register a new metric version before anything writes under it.

``metric_versions`` is append-only. Before this guard, the first paired ingest
after an upgrade minted the new version with ``audited=0`` beside the audited
old one, and ``audit-metric`` then refused that version in that store for good.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from skill_harness.storage.migrations import open_evidence
from skill_harness.storage.models import MetricVersionWrite
from skill_harness.storage.repositories.evidence.metric_versions import (
    UnauditedSuccessorError,
    get_metric_version,
    insert_metric_version,
    plan_audited_metric_registration,
    refuse_unaudited_successor,
    register_audited_metric,
)
from skill_harness.storage.transaction import writer_transaction
from skill_harness.subject.ingest import ORACLE_METRIC_VERSION, write_paired_evidence
from tests.test_subject_ingest import make_log, make_sample

METRIC = "subject:file_contains"
OLD_VERSION = "0.5.2"
TABLES = ("skills", "clauses", "runs", "samples", "oracle_verdicts")


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "evidence.db"


@pytest.fixture
def conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    connection = open_evidence(db_path)
    yield connection
    connection.close()


@pytest.fixture
def skill_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "some-skill"
    directory.mkdir()
    (directory / "SKILL.md").write_text(
        "---\nname: some-skill\ndescription: d\n---\nbody\n", encoding="utf-8"
    )
    return directory


def _register_old(conn: sqlite3.Connection, *, audited: int, metric_id: str = METRIC) -> None:
    with writer_transaction(conn):
        insert_metric_version(
            conn,
            MetricVersionWrite(
                metric_id=metric_id,
                version=OLD_VERSION,
                implementation_hash="b" * 64,
                tier=1,
                audited=audited,
                mechanical_validity_test_passed=1,
                registered_at="2026-12-01T00:00:00.000Z",
            ),
        )


def _ingest(conn: sqlite3.Connection, skill_dir: Path) -> None:
    full = make_log("full", (make_sample("full", 1, 1.0),))
    null = make_log("null", (make_sample("null", 1, 0.0),))
    write_paired_evidence(full=full, null=null, skill_dir=skill_dir, conn=conn)


def _versions(conn: sqlite3.Connection) -> list[tuple[str, int]]:
    return [
        (row[0], row[1])
        for row in conn.execute(
            "SELECT version, audited FROM metric_versions WHERE metric_id = ? ORDER BY version",
            (METRIC,),
        )
    ]


def test_upgraded_audited_store_refuses_ingest_and_writes_nothing(
    conn: sqlite3.Connection, skill_dir: Path, db_path: Path
) -> None:
    _register_old(conn, audited=1)

    with pytest.raises(UnauditedSuccessorError) as exc:
        _ingest(conn, skill_dir)

    assert _versions(conn) == [(OLD_VERSION, 1)]
    for table in TABLES:
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table
    message = str(exc.value)
    assert (
        f'skill-harness audit-metric {METRIC} --attest "<why you accept this build>" '
        f'--execute --evidence-db "{db_path}"'
    ) in message
    assert "Nothing was written" in message


def test_the_named_remedy_then_lets_the_same_ingest_through(
    conn: sqlite3.Connection, skill_dir: Path
) -> None:
    """The upgrade path end to end: refuse, register as told, ingest, still audited."""
    _register_old(conn, audited=1)
    with pytest.raises(UnauditedSuccessorError):
        _ingest(conn, skill_dir)

    assert plan_audited_metric_registration(conn, METRIC).action == "register"
    register_audited_metric(conn, METRIC)
    _ingest(conn, skill_dir)

    assert _versions(conn) == sorted([(OLD_VERSION, 1), (ORACLE_METRIC_VERSION, 1)])
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1


def test_exploratory_store_keeps_minting_unaudited_versions(
    conn: sqlite3.Connection, skill_dir: Path
) -> None:
    _register_old(conn, audited=0)

    _ingest(conn, skill_dir)

    assert _versions(conn) == sorted([(OLD_VERSION, 0), (ORACLE_METRIC_VERSION, 0)])


def test_fresh_store_ingests_unaudited_as_before(conn: sqlite3.Connection, skill_dir: Path) -> None:
    _ingest(conn, skill_dir)

    assert _versions(conn) == [(ORACLE_METRIC_VERSION, 0)]


def test_audited_version_of_another_metric_does_not_refuse(
    conn: sqlite3.Connection, skill_dir: Path
) -> None:
    _register_old(conn, audited=1, metric_id="subject:command_succeeds")

    _ingest(conn, skill_dir)

    assert _versions(conn) == [(ORACLE_METRIC_VERSION, 0)]


def test_check_passes_once_the_version_is_registered(conn: sqlite3.Connection) -> None:
    _register_old(conn, audited=1)
    register_audited_metric(conn, METRIC)

    refuse_unaudited_successor(conn, METRIC, ORACLE_METRIC_VERSION)

    row = get_metric_version(conn, METRIC, ORACLE_METRIC_VERSION)
    assert row is not None and row["audited"] == 1


def test_check_is_read_only(conn: sqlite3.Connection) -> None:
    _register_old(conn, audited=1)
    before = conn.total_changes

    with pytest.raises(UnauditedSuccessorError):
        refuse_unaudited_successor(conn, METRIC, ORACLE_METRIC_VERSION)

    assert conn.total_changes == before
    assert not conn.in_transaction
