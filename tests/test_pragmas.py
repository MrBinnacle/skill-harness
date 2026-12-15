"""A28 — PRAGMA smoke tests: verify that open_evidence and open_runtime return
connections with the expected PRAGMA settings applied.

The structural enforcement of A23 PRAGMA scope requires:
  - foreign_keys = 1 (enabled) on every fresh connection
  - synchronous = FULL on every connection, evidence and runtime (ADR 0003)
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import textwrap
from collections.abc import Callable
from pathlib import Path

import pytest

from skill_harness.storage.context import StorageContext
from skill_harness.storage.migrations import open_db, open_evidence, open_runtime
from skill_harness.storage.repositories.runtime.cost_ledger import list_cost_ledger_for_run

FULL = 2


class TestForeignKeysPragma:
    def test_open_evidence_foreign_keys_on(self, tmp_path: Path) -> None:
        """Fresh open_evidence connection must have PRAGMA foreign_keys = 1."""
        conn = open_evidence(tmp_path / "ev.db")
        try:
            row = conn.execute("PRAGMA foreign_keys").fetchone()
            assert row is not None
            assert row[0] == 1, f"expected foreign_keys=1, got {row[0]}"
        finally:
            conn.close()

    def test_open_runtime_foreign_keys_on(self, tmp_path: Path) -> None:
        """Fresh open_runtime connection must have PRAGMA foreign_keys = 1."""
        conn = open_runtime(tmp_path / "rt.db")
        try:
            row = conn.execute("PRAGMA foreign_keys").fetchone()
            assert row is not None
            assert row[0] == 1, f"expected foreign_keys=1, got {row[0]}"
        finally:
            conn.close()


class TestSynchronousPragma:
    """ADR 0003: every connection, runtime included, commits at synchronous=FULL."""

    @pytest.mark.parametrize("opener", [open_evidence, open_runtime, open_db])
    def test_every_opener_is_full(
        self, tmp_path: Path, opener: Callable[[Path], sqlite3.Connection]
    ) -> None:
        conn = opener(tmp_path / "store.db")
        try:
            assert conn.execute("PRAGMA synchronous").fetchone()[0] == FULL
        finally:
            conn.close()

    def test_storage_context_runtime_is_full(self, tmp_path: Path) -> None:
        with StorageContext(tmp_path / "ev.db", tmp_path / "rt.db") as ctx:
            assert ctx.runtime_conn.execute("PRAGMA synchronous").fetchone()[0] == FULL

    def test_runtime_reopen_is_full(self, tmp_path: Path) -> None:
        open_runtime(tmp_path / "rt.db").close()
        conn = open_runtime(tmp_path / "rt.db")
        try:
            assert conn.execute("PRAGMA synchronous").fetchone()[0] == FULL
        finally:
            conn.close()


_CRASHING_WRITER = textwrap.dedent(
    """
    import os, sys
    from skill_harness.storage.migrations import open_runtime
    from skill_harness.storage.models import CostLedgerWrite
    from skill_harness.storage.repositories.runtime.cost_ledger import insert_cost_ledger_entry
    from skill_harness.storage.transaction import writer_transaction

    conn = open_runtime(sys.argv[1])
    for usd in (0.01, 0.02, 0.03):
        with writer_transaction(conn):
            insert_cost_ledger_entry(conn, CostLedgerWrite(
                ts="2026-12-15T00:00:00.000Z", run_id="run-crash", skill_id=None,
                model_id="m", call_kind="subject", input_tok=1, cache_write_tok=0,
                cache_read_tok=0, output_tok=1, usd=usd,
            ))
    os._exit(0)
    """
)


def test_runtime_recovered_after_a_process_crash_keeps_every_commit_at_full(
    tmp_path: Path,
) -> None:
    """A writer that dies through os._exit after three commits leaves a hot WAL;
    the reopen that recovers it loses no committed row and still runs at FULL."""
    db = tmp_path / "rt.db"
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    subprocess.run([sys.executable, "-c", _CRASHING_WRITER, str(db)], check=True, env=env)
    assert (tmp_path / "rt.db-wal").stat().st_size > 0, (
        "no hot WAL: the crash path was not exercised"
    )

    with StorageContext(tmp_path / "ev.db", db) as ctx:
        assert ctx.runtime_conn.execute("PRAGMA synchronous").fetchone()[0] == FULL
        rows = list_cost_ledger_for_run(ctx.runtime_conn, "run-crash")
    assert sorted(r["usd"] for r in rows) == [0.01, 0.02, 0.03]
