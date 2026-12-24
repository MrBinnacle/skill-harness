"""calibrate must refuse an unregistered judge before it pays for a judge call (#983)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from skill_harness.cli.main import cli
from skill_harness.oracles.calibration.command import calibrate
from skill_harness.storage.context import StorageContext
from skill_harness.storage.models import JudgeWrite
from skill_harness.storage.repositories.evidence.judges import insert_judge


def _pairs(tmp_path: Path) -> Path:
    path = tmp_path / "pairs.jsonl"
    path.write_text(
        "\n".join(
            json.dumps(
                {
                    "pair_id": f"p{i:04d}",
                    "axis": "clarity",
                    "prompt": f"Q{i}",
                    "response_a": f"A{i}",
                    "response_b": f"B{i}",
                    "human_preference": "A",
                    "labeler_id": "lab-001",
                    "labeled_at": "2026-01-01T00:00:00Z",
                }
            )
            for i in range(60)
        ),
        encoding="utf-8",
    )
    return path


def _judge() -> MagicMock:
    judge = MagicMock()
    judge.evaluate_pair.return_value = MagicMock(
        choice="A", position_swap_agreement=1, admissibility_state="admissible"
    )
    return judge


def test_unregistered_judge_is_refused_before_any_call(tmp_path: Path) -> None:
    judge = _judge()
    with (
        StorageContext(tmp_path / "evidence.db", tmp_path / "runtime.db") as ctx,
        pytest.raises(ValueError, match="not registered"),
    ):
        calibrate(
            judge_id="j1",
            axis="clarity",
            pair_set_path=_pairs(tmp_path),
            judge_client=judge,
            evidence_conn=ctx.evidence_conn,
            runtime_conn=ctx.runtime_conn,
            dry_run=False,
        )
    judge.evaluate_pair.assert_not_called()


def test_registered_judge_still_runs_and_saves(tmp_path: Path) -> None:
    judge = _judge()
    with StorageContext(tmp_path / "evidence.db", tmp_path / "runtime.db") as ctx:
        insert_judge(
            ctx.evidence_conn,
            JudgeWrite(
                judge_id="j1",
                model_id="m",
                system_prompt_sha256="0" * 64,
                created_at="2026-01-01T00:00:00.000Z",
            ),
        )
        calibrate(
            judge_id="j1",
            axis="clarity",
            pair_set_path=_pairs(tmp_path),
            judge_client=judge,
            evidence_conn=ctx.evidence_conn,
            runtime_conn=ctx.runtime_conn,
            dry_run=False,
        )
        saved = ctx.evidence_conn.execute("SELECT COUNT(*) FROM calibration_events").fetchone()[0]
    assert judge.evaluate_pair.call_count == 60
    assert saved == 1


def test_cli_refuses_without_a_traceback(tmp_path: Path) -> None:
    with patch("skill_harness.oracles.tier2.judge.JudgeClient.evaluate_pair") as call:
        result = CliRunner().invoke(
            cli,
            [
                "calibrate",
                "j1",
                "clarity",
                str(_pairs(tmp_path)),
                "--execute",
                "--evidence-db",
                str(tmp_path / "evidence.db"),
                "--runtime-db",
                str(tmp_path / "runtime.db"),
            ],
            env={"ANTHROPIC_API_KEY": "sk-ant-test-dummy"},
        )
    call.assert_not_called()
    assert result.exit_code == 1, result.output
    assert "No judge call was made" in result.output
