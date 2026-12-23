"""First-use defects reported against the published 0.4.0 package (2026-12-22).

A reader installed 0.4.0 into a fresh environment and audited a real third-party
skill (obra/superpowers ``test-driven-development``). Four behaviours reproduced:

1. A cold tokenizer cache with no network made ``skill audit`` crash (exit 1,
   traceback) instead of recording the costs as UNMEASURED.
2. DOT graph label escapes (``"RED\\nWrite failing test"``) were reported as
   Windows-style paths, so ``--strict`` failed on a clean skill.
3. ``run ablation`` dry-run printed TESTABLE and a ~0.55 interval for a skill
   that was never imported, and for an evidence DB that does not exist.
4. YAML frontmatter that means the same thing (a quoted value, a trailing
   comment) produced different standing-cost numbers, some of them silently.

Every test here is offline: no API key, no model call, no spend.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from skill_harness.cli.main import cli
from skill_harness.preflight import audit_skill_artifact

BODY = "\n# Body\n\nDo the thing.\n"
PLAIN = "name: demo-skill\ndescription: Checks things. Use when reviewing."


def _skill(tmp_path: Path, frontmatter: str, body: str = BODY, sub: str = "s") -> Path:
    d = tmp_path / sub
    d.mkdir(parents=True, exist_ok=True)
    p = d / "SKILL.md"
    p.write_text(f"---\n{frontmatter}\n---\n{body}", encoding="utf-8")
    return p


# ---------------------------------------------------------------------------
# 4. Frontmatter: equivalent YAML must give one number, or refuse
# ---------------------------------------------------------------------------

# Each variant parses (PyYAML safe_load) to exactly the PLAIN mapping.
EQUIVALENT_ENABLED = {
    "double-quoted description": (
        'name: demo-skill\ndescription: "Checks things. Use when reviewing."'
    ),
    "single-quoted description": (
        "name: demo-skill\ndescription: 'Checks things. Use when reviewing.'"
    ),
    "trailing comment": (
        "name: demo-skill\ndescription: Checks things. Use when reviewing. # note"
    ),
    "quoted name": 'name: "demo-skill"\ndescription: Checks things. Use when reviewing.',
    "quoted name and comment": (
        "name: 'demo-skill' # slug\ndescription: \"Checks things. Use when reviewing.\" # d"
    ),
    "explicit false flag": PLAIN + "\ndisable-model-invocation: false",
}


@pytest.mark.parametrize("label", sorted(EQUIVALENT_ENABLED))
def test_equivalent_frontmatter_gives_identical_standing_cost(tmp_path: Path, label: str) -> None:
    plain = audit_skill_artifact(_skill(tmp_path, PLAIN, sub="plain"))
    variant = audit_skill_artifact(_skill(tmp_path, EQUIVALENT_ENABLED[label], sub="variant"))
    assert plain.standing_cost_raw is not None
    assert variant.standing_cost_raw == plain.standing_cost_raw, label
    assert variant.warn_count == plain.warn_count == 0, [f.code for f in variant.findings]


@pytest.mark.parametrize(
    "flag",
    ["true", "True", "TRUE", "true # human only", "true   #x"],
)
def test_disable_model_invocation_true_variants_are_unlisted(tmp_path: Path, flag: str) -> None:
    report = audit_skill_artifact(_skill(tmp_path, PLAIN + f"\ndisable-model-invocation: {flag}"))
    assert report.standing_cost_raw == 0
    assert report.standing_cost_calibrated == 0


def test_quoted_true_flag_refuses_standing_cost(tmp_path: Path) -> None:
    """A quoted "true" is a YAML string, not a boolean. Whether the runtime
    unlists the skill is not established here, so the number is refused."""
    report = audit_skill_artifact(_skill(tmp_path, PLAIN + '\ndisable-model-invocation: "true"'))
    assert report.standing_cost_raw is None
    assert "disable-model-invocation-ambiguous" in {f.code for f in report.findings}


def test_plain_multiline_description_refuses_standing_cost(tmp_path: Path) -> None:
    """An indented continuation line folds into the description in YAML. The
    single-line parser saw only the first line and reported a low number."""
    fm = "name: demo-skill\ndescription: Checks things.\n  Use when reviewing."
    report = audit_skill_artifact(_skill(tmp_path, fm))
    assert report.standing_cost_raw is None
    assert "standing-cost-unparseable" in {f.code for f in report.findings}


def test_folded_block_scalar_still_unmeasured(tmp_path: Path) -> None:
    fm = "name: demo-skill\ndescription: >-\n  Checks things. Use when reviewing."
    report = audit_skill_artifact(_skill(tmp_path, fm))
    assert report.standing_cost_raw is None


def test_quoted_name_passes_name_check(tmp_path: Path) -> None:
    report = audit_skill_artifact(
        _skill(tmp_path, 'name: "demo-skill"\ndescription: d. Use when x.')
    )
    assert "name-charset" not in {f.code for f in report.findings}


def test_hash_inside_quotes_or_word_is_not_a_comment(tmp_path: Path) -> None:
    a = audit_skill_artifact(
        _skill(tmp_path, 'name: demo-skill\ndescription: "Uses C# and #tags. Use when x."', sub="a")
    )
    b = audit_skill_artifact(
        _skill(tmp_path, "name: demo-skill\ndescription: Uses C# and #tags. Use when x.", sub="b")
    )
    assert a.standing_cost_raw is not None
    # Plain scalar: ' #' starts a comment, 'C#' does not. YAML reads b as
    # "Uses C# and", which is shorter than a.
    assert b.standing_cost_raw is not None
    assert b.standing_cost_raw < a.standing_cost_raw


def test_unterminated_quote_refuses(tmp_path: Path) -> None:
    report = audit_skill_artifact(
        _skill(tmp_path, 'name: demo-skill\ndescription: "Checks things.')
    )
    assert report.standing_cost_raw is None


# ---------------------------------------------------------------------------
# 2. Windows-path check: DOT label escapes are not paths
# ---------------------------------------------------------------------------

DOT_BODY = """
# TDD

```dot
digraph tdd {
    red [label="RED\\nWrite failing test", shape=box];
    verify_red [label="Verify fails\\ncorrectly"];
    red -> verify_red [label="wrong\\nfailure"];
}
```
"""


def test_dot_label_escapes_are_not_windows_paths(tmp_path: Path) -> None:
    report = audit_skill_artifact(_skill(tmp_path, PLAIN, body=DOT_BODY))
    assert "windows-paths" not in {f.code for f in report.findings}


def test_dot_block_does_not_hide_a_real_path_elsewhere(tmp_path: Path) -> None:
    body = DOT_BODY + "\nRun scripts\\helper.py to do things.\n"
    report = audit_skill_artifact(_skill(tmp_path, PLAIN, body=body))
    win = [f for f in report.findings if f.code == "windows-paths"]
    assert len(win) == 1
    assert "1 Windows-style path" in win[0].message


def test_real_path_inside_dot_block_still_detected(tmp_path: Path) -> None:
    body = '\n```dot\ndigraph g { a [label="see scripts\\helper.py"]; }\n```\n'
    report = audit_skill_artifact(_skill(tmp_path, PLAIN, body=body))
    assert "windows-paths" in {f.code for f in report.findings}


def test_strict_passes_on_dot_skill(tmp_path: Path) -> None:
    path = _skill(tmp_path, PLAIN, body=DOT_BODY)
    result = CliRunner().invoke(cli, ["skill", "audit", str(path), "--strict"])
    assert result.exit_code == 0, result.output


# ---------------------------------------------------------------------------
# 1. Cold tokenizer cache without network
# ---------------------------------------------------------------------------


def test_tokenizer_unavailable_records_unmeasured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from skill_harness.oracles.tier1 import verbosity

    def _offline(_name: str) -> object:
        raise ConnectionError("simulated: no network, cold cache")

    monkeypatch.setattr(verbosity, "_enc", None)
    monkeypatch.setattr("tiktoken.get_encoding", _offline)
    (tmp_path / "s").mkdir()
    (tmp_path / "s" / "notes.md").write_text("aux text\n", encoding="utf-8")
    path = _skill(tmp_path, PLAIN)

    report = audit_skill_artifact(path)
    assert report.standing_cost_raw is None
    assert report.fired_cost_raw is None
    assert report.aux_cost_raw is None
    codes = [f.code for f in report.findings]
    assert codes.count("tokenizer-unavailable") == 1
    assert "standing-cost-unparseable" not in codes

    result = CliRunner().invoke(cli, ["skill", "audit", str(path)])
    assert result.exit_code == 0, result.output
    assert "tokenizer-unavailable" in result.output
    assert "Traceback" not in result.output
    strict = CliRunner().invoke(cli, ["skill", "audit", str(path), "--strict"])
    assert strict.exit_code == 1


def test_fresh_process_cold_cache_no_network_exits_cleanly(tmp_path: Path) -> None:
    """The reported reproduction: a new process, an empty tokenizer cache, and
    no reachable network. Not a warmed CI cache."""
    path = _skill(tmp_path, PLAIN)
    cache = tmp_path / "empty-tiktoken-cache"
    cache.mkdir()
    env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
    env.update(
        TIKTOKEN_CACHE_DIR=str(cache),
        HTTPS_PROXY="http://127.0.0.1:9",
        HTTP_PROXY="http://127.0.0.1:9",
        https_proxy="http://127.0.0.1:9",
        http_proxy="http://127.0.0.1:9",
        NO_PROXY="",
        no_proxy="",
    )
    proc = subprocess.run(
        [sys.executable, "-m", "skill_harness.cli.main", "skill", "audit", str(path)],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode == 0, combined
    assert "Traceback" not in combined
    assert "tokenizer-unavailable" in combined
    assert not any(cache.iterdir())


# ---------------------------------------------------------------------------
# 3. Dry-run must not call an unimported skill TESTABLE
# ---------------------------------------------------------------------------


def test_dry_run_without_evidence_db_does_not_claim_testable(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        cli,
        ["run", "ablation", "no-such-skill", "--evidence-db", str(tmp_path / "missing.db")],
    )
    assert result.exit_code == 0, result.output
    out = result.output
    assert "TESTABLE" not in out
    assert "0.55" not in out
    assert "not imported" in out.lower()
    assert "missing.db" in out
    assert "NO CALLS MADE" in out


def test_dry_run_default_db_absent_does_not_claim_testable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["run", "ablation", "no-such-skill"])
    assert result.exit_code == 0, result.output
    assert "TESTABLE" not in result.output
    assert "0.55" not in result.output
    assert not (tmp_path / "evidence.db").exists()
