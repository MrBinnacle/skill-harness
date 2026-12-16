"""A Pi run named for the split oracle refuses before it spends (#611, #944).

A Pi spec carries one ``oracle_command``, so it can never produce both split
scores. These tests drive ``run_paired_evaluation`` end to end with ``FakePi``.
No model is called and nothing is spent. The write-path refusal that backs this
gate is tested directly in ``test_subject_ingest.py``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from skill_harness.storage.migrations import open_evidence
from skill_harness.subject.pi.runner import SplitOracleUnsupportedError, run_paired_evaluation
from tests.test_subject_pi_runner import _fake_for, _install, _spec


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = open_evidence(tmp_path / "evidence.db")
    yield connection
    connection.close()


@pytest.fixture
def skills(tmp_path: Path) -> tuple[Path, Path]:
    from tests.test_subject_pi import SKILL_MD

    treatment = tmp_path / "rebase-trap"
    treatment.mkdir()
    (treatment / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")
    baseline = tmp_path / "baseline-skill"
    baseline.mkdir()
    (baseline / "SKILL.md").write_text(
        "---\nname: baseline-skill\ndescription: A baseline member.\n---\nbody\n",
        encoding="utf-8",
    )
    return treatment, baseline


@pytest.mark.parametrize("scorer_name", ["invariant_oracle", "completion_oracle"])
def test_pi_lane_refuses_split_oracle_before_spend(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    scorer_name: str,
) -> None:
    """#944: a split-oracle name refuses before any subprocess runs."""
    fake = _fake_for(tmp_path, skills)
    _install(monkeypatch, fake)
    spec = replace(_spec(tmp_path, skills), scorer_name=scorer_name)

    with pytest.raises(SplitOracleUnsupportedError, match="split oracle"):
        run_paired_evaluation(spec, conn)

    assert fake.version_probes == [], "the refusal precedes the runtime probe"
    assert fake.epoch_launches == [], "an epoch was launched despite the refusal"
    assert fake.oracle_calls == [], "an oracle ran despite the refusal"
    for table in ("skills", "runs", "samples", "oracle_verdicts"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table
