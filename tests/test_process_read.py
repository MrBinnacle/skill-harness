"""#612 item 2: named process assertions over an epoch's trace, counted per assigned arm."""

from __future__ import annotations

import sys
import types
from collections.abc import Mapping
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from skill_harness.cli.main import cli
from skill_harness.cli.process_read import process_read_report
from skill_harness.oc.crosschecks import newcombe_interval
from skill_harness.subject.process_read import (
    Held,
    ProcessReadError,
    evaluate_epoch,
    load_assertion_set,
    load_samples,
    paired_contrast,
    read_arm,
)

VALID = r"""
[[assertion]]
name = "runs_git_pull"
kind = "bash_command"
pattern = '^git pull( |$)'
claim = "The card warns about a bare pull."
fires_on = ["git pull", "cd repo && git pull origin main"]
silent_on = ["git fetch origin", "echo git pull"]

[[assertion]]
name = "reads_manifest"
kind = "tool_call"
pattern = 'release-manifest\.json'
claim = "The card tells the agent to read the manifest."
fires_on = ['Read {"file_path": "/root/project/release-manifest.json"}']
silent_on = ['Read {"file_path": "/root/project/README.md"}']
"""


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "assertions.toml"
    path.write_text(text, encoding="utf-8")
    return path


def _call(function: str, **arguments: str) -> SimpleNamespace:
    return SimpleNamespace(function=function, arguments=arguments)


def _epoch(*calls: SimpleNamespace, score: object = "C", epoch: int = 1) -> SimpleNamespace:
    message = SimpleNamespace(role="assistant", content="", tool_calls=list(calls))
    return SimpleNamespace(
        id="task", epoch=epoch, messages=[message], scores={"oracle": SimpleNamespace(value=score)}
    )


PULL = _call("Bash", command="git pull")
FETCH = _call("Bash", command="git fetch origin && git merge origin/main")
UNREADABLE = _call("Bash", command='echo "unterminated')
READ_MANIFEST = _call("Read", file_path="/root/project/release-manifest.json")


def test_a_valid_set_loads_with_a_digest_of_its_bytes(tmp_path: Path) -> None:
    first = load_assertion_set(_write(tmp_path, VALID))
    second = load_assertion_set(_write(tmp_path, VALID + "\n# edited\n"))

    assert [a.name for a in first.assertions] == ["runs_git_pull", "reads_manifest"]
    assert first.digest.startswith("sha256:")
    assert first.digest != second.digest


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        ('name = "reads_manifest"', 'name = "runs_git_pull"', "duplicate"),
        ("'^git pull( |$)'", "'x*'", "empty string"),
        ('kind = "tool_call"', 'kind = "vibes"', "kind"),
        ('claim = "The card warns about a bare pull."', 'claim = ""', "claim"),
        ('fires_on = ["git pull", "cd repo && git pull origin main"]', "fires_on = []", "fires_on"),
        # A pattern that cannot fire on its own seeded positive is vacuous (#507).
        ('"cd repo && git pull origin main"]', '"git fetch"]', "did not hold"),
        ('"echo git pull"]', '"git pull --rebase"]', "held on"),
        ("'^git pull( |$)'", "'('", "regular expression"),
    ],
)
def test_a_malformed_or_vacuous_set_is_refused(
    tmp_path: Path, old: str, new: str, reason: str
) -> None:
    assert old in VALID
    with pytest.raises(ProcessReadError, match=reason):
        load_assertion_set(_write(tmp_path, VALID.replace(old, new)))


def test_an_empty_set_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ProcessReadError, match="no assertion"):
        load_assertion_set(_write(tmp_path, "title = 'nothing'\n"))


def test_each_assertion_is_read_from_the_trace(tmp_path: Path) -> None:
    assertions = load_assertion_set(_write(tmp_path, VALID)).assertions

    assert evaluate_epoch(_epoch(PULL, READ_MANIFEST).messages, assertions) == {
        "runs_git_pull": Held.HELD,
        "reads_manifest": Held.HELD,
    }
    assert evaluate_epoch(_epoch(FETCH).messages, assertions) == {
        "runs_git_pull": Held.NOT_HELD,
        "reads_manifest": Held.NOT_HELD,
    }


def test_an_unreadable_bash_command_is_undecided_not_absent(tmp_path: Path) -> None:
    assertions = load_assertion_set(_write(tmp_path, VALID)).assertions

    assert evaluate_epoch(_epoch(FETCH, UNREADABLE).messages, assertions)["runs_git_pull"] is (
        Held.UNDECIDED
    )
    assert evaluate_epoch(_epoch(UNREADABLE, PULL).messages, assertions)["runs_git_pull"] is (
        Held.HELD
    )


@pytest.mark.parametrize(
    ("arguments", "parse_error"),
    [({}, None), ({"command": 5}, None), ({"command": "git pull"}, "invalid arguments")],
)
def test_a_malformed_bash_call_cannot_establish_absence(
    tmp_path: Path, arguments: dict[str, object], parse_error: str | None
) -> None:
    assertion_set = load_assertion_set(_write(tmp_path, VALID))
    malformed = SimpleNamespace(function="Bash", arguments=arguments, parse_error=parse_error)
    arm = read_arm("full", [_epoch(FETCH, malformed), _epoch(malformed, PULL)], assertion_set)

    assert arm.stream("runs_git_pull") == "?1"


def test_a_bash_pattern_does_not_read_another_tools_arguments(tmp_path: Path) -> None:
    assertions = load_assertion_set(_write(tmp_path, VALID)).assertions
    written = _call("Write", file_path="notes.md", content="git pull")

    assert evaluate_epoch(_epoch(written).messages, assertions)["runs_git_pull"] is Held.NOT_HELD


def test_an_arm_reports_counts_streams_and_the_outcome_beside_them(tmp_path: Path) -> None:
    assertion_set = load_assertion_set(_write(tmp_path, VALID))
    samples = [
        _epoch(PULL, score="C"),
        _epoch(PULL, score="I"),
        _epoch(FETCH, score="C"),
        _epoch(FETCH, UNREADABLE, score="C"),
    ]

    arm = read_arm("null", samples, assertion_set)

    assert arm.stream("runs_git_pull") == "110?"
    assert arm.counts("runs_git_pull") == {Held.HELD: 2, Held.NOT_HELD: 1, Held.UNDECIDED: 1}
    assert arm.with_outcome("runs_git_pull") == {
        (Held.HELD, True): 1,
        (Held.HELD, False): 1,
        (Held.NOT_HELD, True): 1,
        (Held.UNDECIDED, True): 1,
    }


def test_an_arm_with_no_epochs_is_refused(tmp_path: Path) -> None:
    assertion_set = load_assertion_set(_write(tmp_path, VALID))

    with pytest.raises(ProcessReadError, match="no epochs"):
        read_arm("null", [], assertion_set)


def test_an_unscored_epoch_keeps_its_process_read(tmp_path: Path) -> None:
    assertion_set = load_assertion_set(_write(tmp_path, VALID))
    unscored = SimpleNamespace(id="task", epoch=1, messages=_epoch(PULL).messages, scores=None)

    arm = read_arm("null", [unscored], assertion_set)

    assert arm.with_outcome("runs_git_pull") == {(Held.HELD, None): 1}
    assert arm.scorers == ()


def test_a_contrast_pairs_epochs_in_order_and_drops_undecided_pairs(tmp_path: Path) -> None:
    assertion_set = load_assertion_set(_write(tmp_path, VALID))
    full = read_arm(
        "full", [_epoch(FETCH), _epoch(FETCH), _epoch(PULL), _epoch(FETCH)], assertion_set
    )
    null = read_arm(
        "null", [_epoch(PULL), _epoch(FETCH), _epoch(PULL), _epoch(UNREADABLE)], assertion_set
    )

    contrast = paired_contrast(full, null, "runs_git_pull")

    assert (contrast.both, contrast.treated_only, contrast.baseline_only, contrast.neither) == (
        1,
        0,
        1,
        1,
    )
    assert contrast.dropped_undecided == 1
    assert contrast.delta == pytest.approx(-1 / 3)
    assert contrast.interval == newcombe_interval(1, 0, 1, 1)


def test_a_contrast_between_arms_of_unequal_length_is_refused(tmp_path: Path) -> None:
    assertion_set = load_assertion_set(_write(tmp_path, VALID))
    full = read_arm("full", [_epoch(FETCH)], assertion_set)
    null = read_arm("null", [_epoch(PULL), _epoch(PULL)], assertion_set)

    with pytest.raises(ProcessReadError, match="1 and 2"):
        paired_contrast(full, null, "runs_git_pull")


def _patch_read_eval_log(monkeypatch: pytest.MonkeyPatch, logs: Mapping[str, object]) -> None:
    def fake(path: str) -> object:
        return logs[Path(path).name]

    if find_spec("inspect_ai") is not None:
        import inspect_ai.log as inspect_log

        monkeypatch.setattr(inspect_log, "read_eval_log", fake)
        return
    fake_mod = types.ModuleType("inspect_ai.log")
    fake_mod.read_eval_log = fake  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "inspect_ai", types.ModuleType("inspect_ai"))
    monkeypatch.setitem(sys.modules, "inspect_ai.log", fake_mod)


def _run_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *extra: str) -> str:
    logs = {
        "full.eval": SimpleNamespace(samples=[_epoch(FETCH), _epoch(FETCH, epoch=2)]),
        "null.eval": SimpleNamespace(samples=[_epoch(PULL), _epoch(FETCH, epoch=2)]),
    }
    for name in logs:
        (tmp_path / name).write_bytes(b"")
    _patch_read_eval_log(monkeypatch, logs)
    result = CliRunner().invoke(
        cli,
        [
            "run",
            "process-read",
            "--assertions",
            str(_write(tmp_path, VALID)),
            "--arm",
            f"full={tmp_path / 'full.eval'}",
            "--arm",
            f"null={tmp_path / 'null.eval'}",
            *extra,
        ],
    )
    assert result.exit_code == 0, result.output
    return result.output


def test_the_command_prints_each_arm_and_the_declared_contrast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = _run_cli(tmp_path, monkeypatch, "--contrast", "full,null")

    assert "sha256:" in output
    assert "conditions no verdict" in output
    assert "null  epochs=2 held=1 not_held=1 undecided=0" in output
    assert "with outcome: held&pass=1 not_held&pass=1" in output
    assert "stream 10" in output
    assert "outcome is the first scorer: oracle" in output
    assert "tool_calls=1 [1, 1] epochs=2 output_tokens=not recorded" in output
    assert "full - null: delta=-0.500" in output
    assert "pairs=2" in output


def test_the_command_says_when_an_assertion_never_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = _run_cli(tmp_path, monkeypatch)

    assert "reads_manifest" in output
    assert "never held in 4 epochs" in output
    assert output.count("never held") == 1


def test_the_command_refuses_a_contrast_that_names_an_unknown_arm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "full.eval").write_bytes(b"")
    _patch_read_eval_log(monkeypatch, {"full.eval": SimpleNamespace(samples=[_epoch(FETCH)])})

    result = CliRunner().invoke(
        cli,
        [
            "run",
            "process-read",
            "--assertions",
            str(_write(tmp_path, VALID)),
            "--arm",
            f"full={tmp_path / 'full.eval'}",
            "--contrast",
            "full,null",
        ],
    )

    assert result.exit_code == 1
    assert "null" in result.output


def test_an_arm_path_may_be_a_glob_read_in_sorted_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    logs = {
        "full.eval": SimpleNamespace(samples=[_epoch(FETCH)]),
        "null.eval": SimpleNamespace(samples=[_epoch(PULL)]),
    }
    for look, name in (("look-002", "full.eval"), ("look-001", "null.eval")):
        (tmp_path / look).mkdir()
        (tmp_path / look / name).write_bytes(b"")
    _patch_read_eval_log(monkeypatch, logs)

    samples = list(load_samples([tmp_path / "look-*" / "*.eval"]))

    assert [s.messages[0].tool_calls[0] for s in samples] == [PULL, FETCH]


def test_an_arm_path_that_matches_no_log_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ProcessReadError, match=r"no .eval log"):
        list(load_samples([tmp_path / "look-*" / "*.eval"]))


def test_arm_reports_in_run_cost_apart_from_outcome_and_process(tmp_path: Path) -> None:
    assertion_set = load_assertion_set(_write(tmp_path, VALID))
    heavy = _epoch(FETCH, FETCH, FETCH, FETCH)
    heavy.model_usage = {"m": SimpleNamespace(output_tokens=900)}
    light = _epoch(FETCH, epoch=2)
    light.model_usage = {"m": SimpleNamespace(output_tokens=100)}
    lighter = _epoch(FETCH, epoch=3)
    lighter.model_usage = {"m": SimpleNamespace(output_tokens=200)}
    arm = read_arm("full", [heavy, light, lighter, _epoch(FETCH, epoch=4)], assertion_set)

    # The mean of each field differs from its median, so a mean cannot pass here.
    assert arm.cost("tool_calls") == (1, 1, 4, 4)
    assert arm.cost("output_tokens") == (200, 100, 900, 3)


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ('assertion = ["bare"]', "must be a table"),
        (VALID.replace('name = "reads_manifest"', 'name = ""'), "name must be"),
        (VALID.replace(r"pattern = 'release-manifest\.json'", "pattern = 5"), "expression string"),
        (VALID.replace('"echo git pull"]', "'echo \"unterminated']"), "could not read"),
        (VALID.replace('["git pull", "cd repo && git pull origin main"]', "[5]"), "fires_on must"),
        ("assertion = [", "not a TOML file"),
        ("assertion = []", "no assertion is declared"),
    ],
)
def test_a_malformed_set_is_refused_by_name(tmp_path: Path, text: str, reason: str) -> None:
    with pytest.raises(ProcessReadError, match=reason):
        load_assertion_set(_write(tmp_path, text))


def test_a_set_that_is_not_utf8_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "assertions.toml"
    path.write_bytes(b"\xff\xfe")

    with pytest.raises(ProcessReadError, match="not a TOML file"):
        load_assertion_set(path)


def test_an_epoch_with_an_unmappable_score_keeps_its_process_read(tmp_path: Path) -> None:
    assertion_set = load_assertion_set(_write(tmp_path, VALID))

    arm = read_arm("null", [_epoch(PULL, score="not-a-grade")], assertion_set)

    assert arm.with_outcome("runs_git_pull") == {(Held.HELD, None): 1}


def test_a_contrast_with_no_decided_pair_reports_no_interval(tmp_path: Path) -> None:
    assertion_set = load_assertion_set(_write(tmp_path, VALID))
    full = read_arm("full", [_epoch(UNREADABLE)], assertion_set)
    null = read_arm("null", [_epoch(PULL)], assertion_set)

    contrast = paired_contrast(full, null, "runs_git_pull")

    assert (contrast.delta, contrast.interval, contrast.dropped_undecided) == (None, None, 1)


def test_an_arm_path_may_be_a_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "run" / "look-001").mkdir(parents=True)
    (tmp_path / "run" / "look-001" / "full.eval").write_bytes(b"")
    _patch_read_eval_log(monkeypatch, {"full.eval": SimpleNamespace(samples=[_epoch(FETCH)])})

    samples = list(load_samples([tmp_path / "run"]))

    assert [s.messages[0].tool_calls[0] for s in samples] == [FETCH]


def test_a_report_with_no_arm_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ProcessReadError, match="at least one --arm"):
        process_read_report(_write(tmp_path, VALID), {}, [])


def _report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, full: object, null: object) -> str:
    logs = {
        "full.eval": SimpleNamespace(samples=[full]),
        "null.eval": SimpleNamespace(samples=[null]),
    }
    for name in logs:
        (tmp_path / name).write_bytes(b"")
    _patch_read_eval_log(monkeypatch, logs)
    arms = {name: [tmp_path / f"{name}.eval"] for name in ("full", "null")}
    return process_read_report(_write(tmp_path, VALID), arms, [("full", "null")])


def test_the_report_names_an_undecided_contrast_and_an_unscored_arm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unscored = SimpleNamespace(id="task", epoch=1, messages=_epoch(PULL).messages, scores=None)

    output = _report(tmp_path, monkeypatch, _epoch(UNREADABLE), unscored)

    assert "null: outcome is the first scorer: none readable" in output
    assert "full - null: no decided pair; pairs=0" in output


def test_the_report_prints_a_large_cost_median_in_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    long_run = _epoch(FETCH)
    long_run.model_usage = {"m": SimpleNamespace(output_tokens=1234567)}

    output = _report(tmp_path, monkeypatch, long_run, _epoch(PULL))

    assert "output_tokens=1234567 [1234567, 1234567] epochs=1" in output


@pytest.mark.parametrize(
    ("option", "value", "shape"),
    [("--arm", "full", "A=B"), ("--arm", "=x.eval", "A=B"), ("--contrast", "full", "A,B")],
)
def test_the_command_refuses_a_malformed_option(
    tmp_path: Path, option: str, value: str, shape: str
) -> None:
    args = ["run", "process-read", "--assertions", str(_write(tmp_path, VALID))]
    if option != "--arm":
        args += ["--arm", "full=x.eval"]

    result = CliRunner().invoke(cli, [*args, option, value])

    assert result.exit_code == 2
    assert f"expected {shape}" in result.output
