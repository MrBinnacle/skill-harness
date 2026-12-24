"""The 0.5.0 upgrade guide must match what the package does (#953)."""

from __future__ import annotations

import json
import re
from pathlib import Path

from click.testing import CliRunner

from skill_harness.cli.main import cli
from skill_harness.storage.repositories.evidence.frozen_cases import (
    PAIRED_FREEZE_BINARY_METRIC_IDS,
)
from skill_harness.subject.ingest import ORACLE_METRIC_VERSION
from skill_harness.subject.paired_eligibility import rule_from_mapping

_GUIDE = Path(__file__).resolve().parents[1] / "docs" / "upgrading-to-0.5.0.md"


def _text() -> str:
    return _GUIDE.read_text(encoding="utf-8")


def test_the_eligibility_example_is_a_rule_the_package_accepts() -> None:
    block = re.search(r"```json\n(.*?)```", _text(), re.DOTALL)
    assert block is not None
    rule = rule_from_mapping(json.loads(block.group(1))["eligibility"])
    assert rule.comparison == "fixed-model"
    assert not rule.fallback_models


def test_the_guide_names_every_auditable_metric_and_the_shipped_version() -> None:
    text = _text()
    assert f"0.5.0 to {ORACLE_METRIC_VERSION}" in text
    assert set(re.findall(r"subject:\w+", text)) == set(PAIRED_FREEZE_BINARY_METRIC_IDS)


def test_the_guide_describes_skill_init_as_it_behaves(tmp_path: Path) -> None:
    skill = tmp_path / "SKILL.md"
    skill.write_text("---\nname: demo\ndescription: d\n---\nRun the tests.\n", encoding="utf-8")
    db = tmp_path / "evidence.db"
    runner = CliRunner()

    default = runner.invoke(cli, ["skill", "init", str(skill), "--evidence-db", str(db)])
    refused = runner.invoke(
        cli, ["skill", "init", str(skill), "--execute", "--evidence-db", str(db)]
    )

    assert default.exit_code == 0, default.output
    assert refused.exit_code == 2, refused.output
    assert not db.exists()


def test_every_command_in_the_guide_exists() -> None:
    runner = CliRunner()
    for args, flags in (
        (["audit-metric"], ("--attest", "--execute", "--evidence-db")),
        (["run", "paired-attempts"], ("--evidence-db",)),
        (["run", "pi-paired"], ("--recover",)),
        (["run", "ablation"], ("--resume", "--max-usd")),
    ):
        assert " ".join(args) in _text()
        result = runner.invoke(cli, [*args, "--help"])
        assert result.exit_code == 0, result.output
        for flag in flags:
            assert flag in result.output


def test_public_copy_warns_that_040_makes_the_paid_call_without_a_flag() -> None:
    """The README ships in the package and is read before 0.5.0 is published."""
    root = _GUIDE.parents[1]
    readme = " ".join((root / "README.md").read_text(encoding="utf-8").split())
    faq = " ".join((root / "docs" / "FAQ.md").read_text(encoding="utf-8").split())
    assert "On version 0.4.0, `skill init PATH` makes the paid call with no flag" in readme
    assert "version 0.4.0 makes that paid call with no flag" in faq
