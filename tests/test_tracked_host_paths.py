"""No tracked document or source file carries a host path under a user profile (#945).

A user-profile path names the account of whoever produced the file. Mutation
receipts generated before #942 stored `module.__file__` as the host printed it, so
frozen receipts published a local account name. The generators now store
placeholders; these tests stop a host path from reaching a tracked file again,
whoever writes it.

`tests/` is not scanned. Its fixtures spell synthetic profile paths on purpose,
to prove that code redacts them.

A failure names the file and line, never the matched text, because CI logs are
public and the matched text is the account name.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]

# A Windows profile (`C:\Users\<name>`, any separator, JSON-escaped or not) or a
# POSIX home (`/home/<name>/`, `/Users/<name>/`). A `<placeholder>` does not match.
PROFILE_PATH = re.compile(r"[A-Za-z]:[\\/]+[Uu]sers[\\/]+[^\\/<\s\"'`]|/(?:home|Users)/[^/<\s\"'`]")


def _tracked(*pathspecs: str) -> list[Path]:
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--", *pathspecs],
        cwd=_REPO_ROOT,
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8")
    return [_REPO_ROOT / rel for rel in listed.split("\0") if rel]


def _offending_lines(paths: list[Path], root: Path = _REPO_ROOT) -> list[str]:
    hits = []
    for path in paths:
        text = path.read_text(encoding="utf-8", errors="replace")
        for number, line in enumerate(text.splitlines(), start=1):
            if PROFILE_PATH.search(line):
                hits.append(f"{path.relative_to(root).as_posix()}:{number}")
    return hits


@pytest.mark.parametrize(
    "text",
    [
        '"module_file": "C:\\\\Users\\\\example\\\\AppData\\\\Local\\\\Temp\\\\x.py"',
        "C:\\Users\\example\\wt\\full",
        "C:/Users/example/wt/full",
        "c:\\users\\example",
        "/home/example/.cache/x",
        "/Users/example/Library/x",
    ],
)
def test_the_pattern_matches_every_profile_spelling(text: str) -> None:
    assert PROFILE_PATH.search(text)


@pytest.mark.parametrize(
    "text",
    [
        "<temporary worktree root>/M-1/src/skill_harness/cli/main.py",
        "<repository root>/src/skill_harness/cli/main.py",
        "<home>/elsewhere/main.py",
        "C:\\Users\\<account>\\AppData",
        "/tmp/mutation-receipt-abc/M-A1/scripts/check_dependency_anchor.py",
        "docs/assurance/anchor-pin-mutation-receipt.json",
    ],
)
def test_the_pattern_ignores_placeholders_and_non_profile_paths(text: str) -> None:
    assert not PROFILE_PATH.search(text)


def test_the_scan_reports_file_and_line_but_not_the_path(tmp_path: Path) -> None:
    planted = tmp_path / "receipt.json"
    planted.write_text(
        '{\n  "module_file": "C:\\\\Users\\\\example\\\\x.py"\n}\n', encoding="utf-8"
    )
    assert _offending_lines([planted], tmp_path) == ["receipt.json:2"]


def test_no_tracked_docs_json_or_markdown_carries_a_user_profile_path() -> None:
    paths = _tracked("docs/*.json", "docs/*.md")
    assert len(paths) > 100, "the scan enumerated too few files to mean anything"
    hits = _offending_lines(paths)
    assert not hits, (
        "USER_PROFILE_PATH: these lines name a host account path. Store a placeholder"
        " such as <temporary worktree root> instead: " + ", ".join(hits)
    )


def test_no_tracked_python_source_carries_a_user_profile_path() -> None:
    paths = _tracked("src/*.py", "scripts/*.py")
    assert len(paths) > 50, "the scan enumerated too few files to mean anything"
    hits = _offending_lines(paths)
    assert not hits, (
        "USER_PROFILE_PATH: these lines name a host account path. Resolve the path"
        " from the repository root instead: " + ", ".join(hits)
    )
