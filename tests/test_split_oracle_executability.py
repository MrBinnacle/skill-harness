"""A split-oracle run refuses before it writes evidence it cannot support (#611, #944).

The Pi lane builds its samples directly and never reaches ``parse_eval_log``,
so these tests drive ``run_paired_evaluation`` end to end with ``FakePi``. No
model is called and nothing is spent.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from skill_harness.storage.migrations import open_evidence
from skill_harness.subject.ingest import PairedLogMismatchError
from skill_harness.subject.pi.runner import run_paired_evaluation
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
def test_pi_lane_refuses_single_score_split_oracle(
    tmp_path: Path,
    skills: tuple[Path, Path],
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    scorer_name: str,
) -> None:
    """#944: one oracle command under a split-oracle name writes nothing."""
    fake = _fake_for(tmp_path, skills)
    _install(monkeypatch, fake)
    spec = replace(_spec(tmp_path, skills), scorer_name=scorer_name)

    with pytest.raises(PairedLogMismatchError, match="registered split oracle"):
        run_paired_evaluation(spec, conn)

    assert len(fake.oracle_calls) == 2, "the refusal is reached after the epochs ran"
    for table in ("skills", "runs", "samples", "oracle_verdicts"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table
