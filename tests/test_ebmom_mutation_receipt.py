"""The #360 mutation-receipt generator records no host path (#945).

`scripts/ebmom_mutation_receipt.py` wrote `module.__file__` as the host printed
it, so `docs/assurance/ebmom-gate-mutation-receipt.json` carried the account's
temporary directory. These tests drive `run_case` with fake subprocesses and
check what each call site stores, for a clean run and for a run that escaped its
worktree.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _load() -> ModuleType:
    if str(_SCRIPTS) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS))
    spec = importlib.util.spec_from_file_location(
        "ebmom_mutation_receipt", _SCRIPTS / "ebmom_mutation_receipt.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["ebmom_mutation_receipt"] = module
    spec.loader.exec_module(module)
    return module


MODULE = _load()


def _names_root(text: str, root: Path) -> bool:
    # A note quotes paths with !r, which doubles each Windows backslash.
    return root.as_posix() in text.replace("\\\\", "/").replace("\\", "/")


def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolved: Path) -> Any:
    mutant = MODULE.MUTANTS[0]
    tree = tmp_path / "work" / mutant.mutant_id
    target = tree / MODULE.TARGET_REL
    target.parent.mkdir(parents=True)
    target.write_text(mutant.old + "\n", encoding="utf-8")

    def fake_run(argv: list[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(argv, 0, b"0" * 40, b"")

    monkeypatch.setattr(MODULE.subprocess, "run", fake_run)
    monkeypatch.setattr(MODULE, "_module_file", lambda root: str(resolved / MODULE.TARGET_REL))
    outcomes = iter([(0, "1 passed"), (1, "FAILED tests/test_x.py::t - x\n1 failed")])
    monkeypatch.setattr(MODULE, "_run_pytest", lambda root, sel: next(outcomes))
    return MODULE.run_case(mutant, "0" * 40, tree.parent)


def test_run_case_records_module_file_without_the_temporary_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mutant_id = MODULE.MUTANTS[0].mutant_id
    result = _run(tmp_path, monkeypatch, tmp_path / "work" / mutant_id)

    assert result.verdict == "KILLED"
    expected = f"<temporary worktree root>/{mutant_id}/src/skill_harness/aggregation/fit.py"
    assert result.clean["module_file"] == expected
    assert result.mutant["module_file"] == expected


def test_a_run_outside_its_worktree_still_fails_and_records_no_host_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _run(tmp_path, monkeypatch, MODULE.REPO)

    assert result.verdict == "INVALID_ISOLATION"
    assert result.clean["module_file"] == "<repository root>/src/skill_harness/aggregation/fit.py"
    recorded = [*map(str, result.clean.values()), *result.notes]
    leaked = [
        s for s in recorded for root in (MODULE.REPO, Path.home(), tmp_path) if _names_root(s, root)
    ]
    assert len(leaked) == 0, "the case records a host root"


def test_a_sibling_worktree_whose_name_extends_this_one_is_an_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#948: ``M-1`` is a string prefix of ``M-10`` and not its parent."""
    sibling = tmp_path / "work" / f"{MODULE.MUTANTS[0].mutant_id}0"
    assert _run(tmp_path, monkeypatch, sibling).verdict == "INVALID_ISOLATION"


@pytest.mark.parametrize(("verdict", "code"), [("INVALID_ISOLATION", 1), ("KILLED", 0)])
def test_main_exits_nonzero_when_a_case_escaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verdict: str, code: int
) -> None:
    mutant = MODULE.MUTANTS[0]
    result = MODULE.CaseResult(
        mutant.mutant_id, mutant.obligation, mutant.description, mutant.selection, verdict
    )
    monkeypatch.setattr(
        MODULE.subprocess, "run", lambda argv, **_: subprocess.CompletedProcess(argv, 0, b"", b"")
    )
    monkeypatch.setattr(MODULE, "MUTANTS", (mutant,))
    monkeypatch.setattr(MODULE, "run_case", lambda m, c, w: result)
    assert MODULE.main(["--out", str(tmp_path / "receipt.json")]) == code
