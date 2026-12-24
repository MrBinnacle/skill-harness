"""Tests for the v0.2 subject layer (HarnessPin + inspect adapter surface).

The [inspect] extra is NOT installed in the default dev/CI environment, so
these tests cover exactly what must hold without it: pin semantics, the typed
not-installed error, and input validation. The full agentic path is verified
behaviorally in an inspect-equipped venv (see v0.2-preregistration.md).
"""

from __future__ import annotations

import os
from importlib.util import find_spec
from pathlib import Path

import pytest
from pydantic import ValidationError

from skill_harness.subject.pin import HarnessPin

INSPECT_INSTALLED = find_spec("inspect_ai") is not None


# Digest-pinned reference: capture() accepts it as-is (content-addressed),
# so no Docker daemon is needed in the dev/CI environment.
PINNED_IMAGE = "aisiuk/inspect-tool-support@sha256:" + "a" * 64


def make_pin(**overrides: object) -> HarnessPin:
    kwargs: dict[str, object] = {
        "agent_version": "2.1.197",
        "model": "openrouter/anthropic/claude-haiku-4.5",
        "sandbox": "docker",
        "cwd": "/root",
        "sandbox_image": PINNED_IMAGE,
    }
    kwargs.update(overrides)
    return HarnessPin.capture(**kwargs)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# HarnessPin
# ---------------------------------------------------------------------------


def test_capture_refuses_auto_agent_version() -> None:
    with pytest.raises(ValueError, match="auto"):
        make_pin(agent_version="auto")


@pytest.mark.parametrize(
    "value",
    [
        "latest",
        "",
        "2.1",
        "^2.1.347",
        "2.1.347 ",
        "2.1.347\n",
        "02.1.347",
        "2.01.347",
        "2.1.0347",
        "2x1x347",
        "2.1.347.0",
        "2.1.٣",
    ],
)
def test_capture_requires_exact_agent_release(value: str) -> None:
    with pytest.raises(ValueError, match="exact"):
        make_pin(agent_version=value)


@pytest.mark.parametrize("value", ["2.1.347", "0.0.0", "10.20.30"])
def test_capture_accepts_exact_release(value: str) -> None:
    assert make_pin(agent_version=value).agent_version == value


def test_capture_reads_live_environment_not_hand_typed_values() -> None:
    pin = make_pin()
    # dev env does not have the extra installed; the pin must SAY so rather
    # than omit the field or invent a version.
    expected = "NOT-INSTALLED" if not INSPECT_INSTALLED else pin.inspect_ai_version
    assert pin.inspect_ai_version == expected
    assert pin.inspect_ai_version != ""


def test_fingerprint_is_stable_and_discriminates() -> None:
    a, b = make_pin(), make_pin()
    assert a.fingerprint() == b.fingerprint()
    assert make_pin(cwd="/work").fingerprint() != a.fingerprint()


def test_pin_is_frozen() -> None:
    pin = make_pin()
    with pytest.raises(ValidationError):
        pin.model = "other"


# ---------------------------------------------------------------------------
# HarnessPin — sandbox image / env / disallowed_tools (pre-reg pin row)
# ---------------------------------------------------------------------------


def test_capture_accepts_digest_reference_without_docker() -> None:
    # content-addressed reference — no daemon consulted, used verbatim
    assert make_pin().sandbox_image == PINNED_IMAGE


def test_capture_refuses_unresolvable_floating_tag(monkeypatch: pytest.MonkeyPatch) -> None:
    import skill_harness.subject.pin as pin_mod

    def no_daemon(cmd: list[str], *, timeout: int) -> object:
        raise ValueError("docker unavailable while resolving the sandbox image")

    monkeypatch.setattr(pin_mod, "_run_docker", no_daemon)
    with pytest.raises(ValueError, match="docker unavailable"):
        make_pin(sandbox_image="aisiuk/inspect-tool-support")


def test_capture_resolves_floating_tag_via_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    import skill_harness.subject.pin as pin_mod

    def fake_docker(cmd: list[str], *, timeout: int) -> subprocess.CompletedProcess[str]:
        assert cmd[:3] == ["docker", "image", "inspect"]
        return subprocess.CompletedProcess(cmd, 0, stdout=PINNED_IMAGE + "\n", stderr="")

    monkeypatch.setattr(pin_mod, "_run_docker", fake_docker)
    pin = make_pin(sandbox_image="aisiuk/inspect-tool-support")
    assert pin.sandbox_image == PINNED_IMAGE


def test_disallowed_tools_sorted_for_canonical_fingerprint() -> None:
    a = make_pin(disallowed_tools=("WebSearch", "Bash"))
    b = make_pin(disallowed_tools=("Bash", "WebSearch"))
    assert a.disallowed_tools == ("Bash", "WebSearch")
    assert a.fingerprint() == b.fingerprint()


def test_env_and_disallowed_tools_discriminate_fingerprints() -> None:
    base = make_pin()
    assert make_pin(env={"FOO": "1"}).fingerprint() != base.fingerprint()
    assert make_pin(disallowed_tools=("Bash",)).fingerprint() != base.fingerprint()
    assert make_pin(sandbox_image=PINNED_IMAGE.replace("a" * 64, "b" * 64)).fingerprint() != (
        base.fingerprint()
    )


# ---------------------------------------------------------------------------
# Pinned compose generation (pure — no extra required)
# ---------------------------------------------------------------------------


def test_write_pinned_compose_injects_digest_and_mirrors_generic(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from skill_harness.subject.inspect_adapter import write_pinned_compose

    path = write_pinned_compose(make_pin(), compose_dir=tmp_path)
    content = path.read_text(encoding="utf-8")
    assert f'image: "{PINNED_IMAGE}"' in content
    # mirror inspect_ai's generic compose knobs exactly
    for line in ('command: "tail -f /dev/null"', "init: true", "network_mode: none"):
        assert line in content
    # content-hashed name → rewrites are idempotent
    assert path == write_pinned_compose(make_pin(), compose_dir=tmp_path)


_GOLDEN_PINNED_COMPOSE_NAME = "skill-harness-compose-610a65c92da3.yaml"
_GOLDEN_PINNED_COMPOSE_TEXT = (
    "# skill-harness pinned compose (generated from the harness pin)\n"
    "# Mirrors inspect_ai's auto-compose; image is digest-pinned for admissibility.\n"
    "services:\n"
    "  default:\n"
    f'    image: "{PINNED_IMAGE}"\n'
    '    command: "tail -f /dev/null"\n'
    "    init: true\n"
    "    network_mode: none\n"
    "    stop_grace_period: 1s\n"
)


def test_write_pinned_compose_bytes_match_pre_sidecar_golden(tmp_path: Path) -> None:
    """#620: existing receipts carry this compose hash, so the sidecar refactor
    must leave the no-sidecar file name and bytes exactly as main wrote them.
    The literal was captured from unmodified main before the refactor. Bytes
    are compared after the platform newline translation ``write_text`` applies."""
    from skill_harness.subject.inspect_adapter import write_pinned_compose

    path = write_pinned_compose(make_pin(), compose_dir=tmp_path)
    assert path.name == _GOLDEN_PINNED_COMPOSE_NAME
    expected = _GOLDEN_PINNED_COMPOSE_TEXT.replace("\n", os.linesep).encode("utf-8")
    assert path.read_bytes() == expected


def test_write_pinned_compose_refuses_unpinned_or_nondocker(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from skill_harness.subject.inspect_adapter import write_pinned_compose

    with pytest.raises(ValueError, match="only 'docker'"):
        write_pinned_compose(make_pin(sandbox="local"), compose_dir=tmp_path)
    unpinned = HarnessPin(
        inspect_ai_version="x",
        inspect_swe_version="x",
        agent_version="2.1.197",
        model="m",
        sandbox="docker",
        sandbox_image="aisiuk/inspect-tool-support",  # floating tag
        cwd="/root",
    )
    with pytest.raises(ValueError, match="not digest-pinned"):
        write_pinned_compose(unpinned, compose_dir=tmp_path)


def test_write_pinned_compose_default_dir_is_private_per_call() -> None:
    """S3: with compose_dir omitted, each call gets its OWN private, unpredictable
    directory (tempfile.mkdtemp) rather than a shared-namespace filename inside
    tempfile.gettempdir() — nothing for a co-tenant to pre-plant a symlink into.

    This intentionally changes the DEFAULT path's idempotency (two no-compose_dir
    calls for the same pin now land in different directories); build_paired_tasks
    and this test suite's other write_pinned_compose tests all pass an explicit
    compose_dir, which keeps the tested idempotent-same-path contract for callers
    who supply their own directory.
    """
    import shutil
    import tempfile
    from pathlib import Path

    from skill_harness.subject.inspect_adapter import write_pinned_compose

    pin = make_pin()
    path1 = write_pinned_compose(pin)
    path2 = write_pinned_compose(pin)
    try:
        assert path1.parent != path2.parent, "each default call must get a private directory"
        assert path1.parent != Path(tempfile.gettempdir())
        assert path1.read_text(encoding="utf-8") == path2.read_text(encoding="utf-8")
    finally:
        shutil.rmtree(path1.parent, ignore_errors=True)
        shutil.rmtree(path2.parent, ignore_errors=True)


def test_write_pinned_compose_default_dir_registered_for_cleanup() -> None:
    """F-6 (S55 hostile review): the default (no compose_dir) path creates a
    private mkdtemp directory per call and, pre-fix, nothing ever removed it --
    every eval() run leaked one directory (the sibling test above works around
    this today with its own manual `shutil.rmtree` in `finally`). The fix
    registers auto-created dirs for atexit cleanup; this test invokes the
    cleanup callback directly rather than waiting on real interpreter exit.
    """
    import shutil

    from skill_harness.subject import inspect_adapter
    from skill_harness.subject.inspect_adapter import write_pinned_compose

    pin = make_pin()
    path = write_pinned_compose(pin)
    try:
        assert path.parent in inspect_adapter._auto_created_compose_dirs, (
            "F-6: the auto-created compose dir must be registered for cleanup"
        )
        assert path.exists()
        inspect_adapter._cleanup_auto_created_compose_dirs()
        assert not path.parent.exists(), "F-6: cleanup must actually remove the directory"
    finally:
        shutil.rmtree(path.parent, ignore_errors=True)


def test_write_pinned_compose_explicit_compose_dir_not_tracked(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """F-6 regression guard: a caller-supplied compose_dir is caller-owned --
    the cleanup registry must never track (and therefore never later delete)
    a directory the caller passed in explicitly.
    """
    from skill_harness.subject import inspect_adapter
    from skill_harness.subject.inspect_adapter import write_pinned_compose

    pin = make_pin()
    write_pinned_compose(pin, compose_dir=tmp_path)
    assert tmp_path not in inspect_adapter._auto_created_compose_dirs, (
        "F-6: caller-supplied compose_dir must not be tracked for auto-cleanup"
    )


def test_write_pinned_compose_refuses_existing_symlink(  # type: ignore[no-untyped-def]
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S3: refuses to write through a pre-existing symlink at the target path
    rather than following it (write_text() would otherwise overwrite whatever
    the symlink points at). Simulated via monkeypatch rather than a real
    os.symlink() call — symlink creation needs elevated privilege on Windows
    CI runners, but the guard's is_symlink() check behaves identically either
    way."""
    from pathlib import Path

    from skill_harness.subject.inspect_adapter import write_pinned_compose

    pin = make_pin()  # built BEFORE patching — capture() itself reads files via Path
    monkeypatch.setattr(Path, "is_symlink", lambda self: True)
    with pytest.raises(RuntimeError, match="symlink"):
        write_pinned_compose(pin, compose_dir=tmp_path)


def test_write_pinned_compose_refuses_content_mismatch_after_write(  # type: ignore[no-untyped-def]
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S3: if the file on disk doesn't match what was just written when read
    back, refuse rather than return a path whose content may belong to a
    racing writer. Simulated by forcing read_text() to return different bytes
    than write_text() just wrote (stands in for a same-UID writer racing this
    call between the write and the read-back)."""
    from pathlib import Path

    from skill_harness.subject.inspect_adapter import write_pinned_compose

    pin = make_pin()  # built BEFORE patching — capture() itself reads files via Path
    monkeypatch.setattr(Path, "read_text", lambda self, encoding=None: "tampered content")
    with pytest.raises(RuntimeError, match="mismatch"):
        write_pinned_compose(pin, compose_dir=tmp_path)


# ---------------------------------------------------------------------------
# Adapter surface without the optional extra
# ---------------------------------------------------------------------------


@pytest.mark.skipif(INSPECT_INSTALLED, reason="extra installed; error path unreachable")
def test_build_paired_tasks_raises_typed_error_without_extra(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from skill_harness.subject.inspect_adapter import (
        SubjectLayerNotInstalledError,
        build_paired_tasks,
    )

    skill = tmp_path / "some-skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: some-skill\n---\nbody\n", encoding="utf-8")
    with pytest.raises(SubjectLayerNotInstalledError, match=r"skill-harness\[inspect\]"):
        build_paired_tasks(
            skill_dir=skill,
            prompt="do a thing",
            oracle="file_contains",
            oracle_arg="out.txt",
            oracle_target="ok",
            pin=make_pin(),
        )


# ---------------------------------------------------------------------------
# C6 — oracle_target validation + infra-failure/wrong-answer split
#
# Regression coverage for a hostile-review finding: ``oracle_target``
# defaulting to "" made the ``file_contains`` substring check vacuously true
# (any existing file passes), and a bare ``except Exception`` around
# ``sandbox().read_file`` mapped ANY sandbox/infra failure (docker hiccup,
# timeout, OOM) to an admissible ``Score(INCORRECT)`` — an apparatus outage
# recorded as evidence the skill under test failed. The validation check is
# pure Python and runs before the lazy ``inspect_ai`` import, so it is
# testable regardless of whether the optional extra is installed. The
# scorer-body checks need the real ``inspect_ai`` scorer/sandbox types.
# ---------------------------------------------------------------------------


def test_build_paired_tasks_refuses_empty_oracle_target_for_file_contains(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from skill_harness.subject.inspect_adapter import build_paired_tasks

    skill = tmp_path / "some-skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: some-skill\ndescription: a test skill\n---\nbody\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="oracle_target"):
        build_paired_tasks(
            skill_dir=skill,
            prompt="do a thing",
            oracle="file_contains",
            oracle_arg="out.txt",
            # oracle_target omitted — must not default to a vacuous check
            pin=make_pin(),
        )


def test_build_paired_tasks_refuses_nul_byte_in_oracle_arg(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """S6 defense-in-depth: oracle_arg reaches a shell string / f-string
    sandbox path with no escaping (see the TRUST BOUNDARY docstring note on
    build_paired_tasks). A NUL byte is never valid in either, so rejecting it
    costs nothing for legitimate operator-authored oracle_arg values."""
    from skill_harness.subject.inspect_adapter import build_paired_tasks

    skill = tmp_path / "some-skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: some-skill\ndescription: a test skill\n---\nbody\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="NUL byte"):
        build_paired_tasks(
            skill_dir=skill,
            prompt="do a thing",
            oracle="command_succeeds",
            oracle_arg="pytest -q\x00; rm -rf /",
            pin=make_pin(),
        )


def test_build_paired_tasks_refuses_nul_byte_in_oracle_target(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from skill_harness.subject.inspect_adapter import build_paired_tasks

    skill = tmp_path / "some-skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: some-skill\ndescription: a test skill\n---\nbody\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="NUL byte"):
        build_paired_tasks(
            skill_dir=skill,
            prompt="do a thing",
            oracle="file_contains",
            oracle_arg="out.txt",
            oracle_target="expected\x00value",
            pin=make_pin(),
        )


@pytest.mark.skipif(not INSPECT_INSTALLED, reason="requires the optional inspect extra")
def test_build_paired_tasks_allows_empty_oracle_target_for_command_succeeds(tmp_path) -> None:  # type: ignore[no-untyped-def]
    # command_succeeds never reads oracle_target in the scorer (only exit
    # code matters) — the validation must be scoped to file_contains, not
    # a blanket "oracle_target always required".
    from skill_harness.subject.inspect_adapter import build_paired_tasks

    skill = tmp_path / "some-skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: some-skill\ndescription: a test skill\n---\nbody\n", encoding="utf-8"
    )
    tasks = build_paired_tasks(
        skill_dir=skill,
        prompt="do a thing",
        oracle="command_succeeds",
        oracle_arg="pytest -q",
        pin=make_pin(),
    )
    assert set(tasks) == {"full", "null"}


@pytest.mark.skipif(not INSPECT_INSTALLED, reason="requires the optional inspect extra")
def test_build_paired_tasks_passes_setup_to_both_arms(tmp_path) -> None:  # type: ignore[no-untyped-def]
    # A fixture that needs an executable helper (e.g. a stub CLI planted via
    # files=) cannot get its +x bit through the bytes-only files path — the
    # per-sample setup script is the delivery mechanism. The SAME script must
    # reach both arms: cross-arm environment equality is the paired contract.
    from skill_harness.subject.inspect_adapter import build_paired_tasks

    skill = tmp_path / "some-skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: some-skill\ndescription: a test skill\n---\nbody\n", encoding="utf-8"
    )
    setup = "#!/usr/bin/env bash\nchmod +x /root/bin/gh\n"
    tasks = build_paired_tasks(
        skill_dir=skill,
        prompt="do a thing",
        oracle="command_succeeds",
        oracle_arg="true",
        pin=make_pin(),
        setup=setup,
    )
    assert tasks["full"].dataset[0].setup == setup
    assert tasks["null"].dataset[0].setup == setup


@pytest.mark.skipif(not INSPECT_INSTALLED, reason="requires the optional inspect extra")
# Inspect's eval loop leaves anyio memory streams unclosed; they are its own.
@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
def test_split_producer_ingests_both_scores(tmp_path: Path) -> None:
    """#611 B1: a split-mode task logs both registered scores, and ingest takes them.

    The model is ``mockllm`` and the solver only places the skill description in
    the Full transcript, so no model is called. The two oracle commands exit
    differently, so the two lattices must differ.
    """
    import gc
    import json

    from inspect_ai import eval as inspect_eval
    from inspect_ai.model import ChatMessageSystem
    from inspect_ai.solver import Generate, Solver, TaskState, solver

    from skill_harness.storage.migrations import open_evidence
    from skill_harness.subject.ingest import ingest_paired_eval_logs
    from skill_harness.subject.inspect_adapter import build_paired_tasks

    description = "Preserve original ancestry when integrating work."
    skill = tmp_path / "some-skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        f"---\nname: some-skill\ndescription: {description}\n---\nbody\n", encoding="utf-8"
    )

    @solver  # type: ignore[untyped-decorator]
    def deliver(listing: str) -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            if listing:
                state.messages.insert(0, ChatMessageSystem(content=listing))
            return state

        return solve

    tasks = build_paired_tasks(
        skill_dir=skill,
        prompt="Integrate the teammate's work.",
        oracle="invariant_oracle",
        oracle_arg="exit 0",
        completion_arg="exit 1",
        pin=make_pin(cwd=tmp_path.as_posix()),
        compose_dir=tmp_path,
    )
    logs = {}
    for arm, task in tasks.items():
        [log] = inspect_eval(
            task,
            model="mockllm/model",
            solver=deliver(description if arm == "full" else ""),
            sandbox="local",
            log_dir=str(tmp_path / "logs" / arm),
            display="none",
        )
        assert log.samples is not None
        assert {k: v.value for k, v in log.samples[0].scores.items()} == {
            "invariant_oracle": "C",
            "completion_oracle": "I",
        }
        logs[arm] = Path(log.location)

    conn = open_evidence(tmp_path / "evidence.db")
    try:
        result = ingest_paired_eval_logs(
            full_log=logs["full"], null_log=logs["null"], skill_dir=skill, conn=conn
        )
        config = json.loads(
            conn.execute(
                "SELECT config_json FROM runs WHERE run_id = ?", (result.run_id,)
            ).fetchone()[0]
        )
    finally:
        conn.close()
    assert config["outcome_type"] == "invariant"
    assert config["paired_cells"]["both_pass"] == 1
    assert config["paired_cells_completion"]["both_fail"] == 1
    gc.collect()  # surface Inspect's unclosed streams under this test's filter


@pytest.mark.parametrize(
    ("oracle", "completion_arg"),
    [("invariant_oracle", ""), ("command_succeeds", "exit 0")],
)
def test_build_paired_tasks_binds_completion_arg_to_split_mode(
    tmp_path: Path, oracle: str, completion_arg: str
) -> None:
    """#611 B1: the completion command is present if and only if the oracle is split."""
    from skill_harness.subject.inspect_adapter import build_paired_tasks

    skill = tmp_path / "some-skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: some-skill\n---\n", encoding="utf-8")
    with pytest.raises(ValueError, match="completion_arg"):
        build_paired_tasks(
            skill_dir=skill,
            prompt="p",
            oracle=oracle,  # type: ignore[arg-type]
            oracle_arg="exit 0",
            completion_arg=completion_arg,
            pin=make_pin(),
        )


def test_build_paired_tasks_refuses_nul_byte_in_completion_arg(tmp_path: Path) -> None:
    from skill_harness.subject.inspect_adapter import build_paired_tasks

    with pytest.raises(ValueError, match="NUL"):
        build_paired_tasks(
            skill_dir=tmp_path,
            prompt="p",
            oracle="invariant_oracle",
            oracle_arg="exit 0",
            completion_arg="exit\x00 0",
            pin=make_pin(),
        )


def test_build_paired_tasks_refuses_setup_naming_existing_path(tmp_path) -> None:  # type: ignore[no-untyped-def]
    # Inspect resolves a setup value that names an existing file into that
    # file's contents (the same path-resolution footgun files_as_data_uris
    # defends against on the files= path). A caller passing a path instead of
    # contents is ambiguous — refuse it before anything reaches Inspect.
    from skill_harness.subject.inspect_adapter import build_paired_tasks

    skill = tmp_path / "some-skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: some-skill\ndescription: a test skill\n---\nbody\n", encoding="utf-8"
    )
    script = tmp_path / "setup.sh"
    script.write_text("echo hi\n", encoding="utf-8")
    with pytest.raises(ValueError, match="setup"):
        build_paired_tasks(
            skill_dir=skill,
            prompt="do a thing",
            oracle="command_succeeds",
            oracle_arg="true",
            pin=make_pin(),
            setup=str(script),
        )


def test_build_paired_tasks_refuses_nul_byte_in_setup(tmp_path) -> None:  # type: ignore[no-untyped-def]
    # Mirror of the S6 oracle_arg/oracle_target NUL guard: never valid in a
    # shell script, only enables truncation-style confusion downstream.
    from skill_harness.subject.inspect_adapter import build_paired_tasks

    skill = tmp_path / "some-skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: some-skill\ndescription: a test skill\n---\nbody\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="NUL"):
        build_paired_tasks(
            skill_dir=skill,
            prompt="do a thing",
            oracle="command_succeeds",
            oracle_arg="true",
            pin=make_pin(),
            setup="echo hi\x00",
        )


@pytest.mark.skipif(not INSPECT_INSTALLED, reason="requires the optional inspect extra")
def test_file_contains_scorer_missing_file_scores_incorrect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A genuinely missing file is a wrong answer, not an apparatus fault —
    # this must keep scoring INCORRECT (not crash, not go admissible-void).
    import asyncio

    import inspect_ai.util as inspect_util
    from inspect_ai.scorer import INCORRECT

    from skill_harness.subject.inspect_adapter import _build_scorer

    class MissingFileSandbox:
        async def read_file(self, path: str) -> str:
            raise FileNotFoundError(f"no such file: {path}")

    monkeypatch.setattr(inspect_util, "sandbox", lambda: MissingFileSandbox())

    score_fn = _build_scorer("file_contains", "out.txt", "ok", "/root")
    result = asyncio.run(score_fn(None, None))
    assert result.value == INCORRECT


@pytest.mark.skipif(not INSPECT_INSTALLED, reason="requires the optional inspect extra")
def test_file_contains_scorer_propagates_infra_failure_instead_of_scoring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # RED regression for the C6 finding: an infra/apparatus failure (docker
    # stall, timeout, OOM) reading the sandbox file must propagate as an
    # exception — never be converted into an admissible Score in either
    # direction. Inspect's own eval() harness then marks the run as errored,
    # which the ingest write path (write_paired_evidence) already refuses
    # to admit (EvalLogNotSuccessError) rather than silently scoring it.
    import asyncio

    import inspect_ai.util as inspect_util

    from skill_harness.subject.inspect_adapter import _build_scorer

    class FlakySandbox:
        async def read_file(self, path: str) -> str:
            raise TimeoutError("docker daemon unresponsive")

    monkeypatch.setattr(inspect_util, "sandbox", lambda: FlakySandbox())

    score_fn = _build_scorer("file_contains", "out.txt", "ok", "/root")
    with pytest.raises(TimeoutError, match="docker daemon unresponsive"):
        asyncio.run(score_fn(None, None))


# ---------------------------------------------------------------------------
# files_as_data_uris (pure stdlib — the sandbox-files delivery guard)
# ---------------------------------------------------------------------------


def test_files_as_data_uris_round_trips_contents() -> None:
    import base64

    from skill_harness.subject.inspect_adapter import files_as_data_uris

    files = {"/root/repo/a.py": "print('hi')\n", "/root/repo/pkg/__init__.py": ""}
    encoded = files_as_data_uris(files)

    assert set(encoded) == set(files)
    for dest, uri in encoded.items():
        prefix = "data:text/plain;base64,"
        assert uri.startswith(prefix)
        assert base64.b64decode(uri[len(prefix) :]).decode("utf-8") == files[dest]


def test_files_as_data_uris_round_trips_binary_contents() -> None:
    # Binary fixtures (e.g. OOXML zip archives) must survive delivery
    # byte-for-byte; UTF-8 text encoding would corrupt them.
    import base64

    from skill_harness.subject.inspect_adapter import files_as_data_uris

    payload = bytes(range(256)) + b"PK\x03\x04"
    encoded = files_as_data_uris({"/root/fixture.docx": payload})
    (uri,) = encoded.values()
    prefix = "data:application/octet-stream;base64,"
    assert uri.startswith(prefix)
    assert base64.b64decode(uri[len(prefix) :]) == payload


def test_files_as_data_uris_empty_string_never_resolves_as_a_path() -> None:
    # Regression: Inspect resolves Sample.files values against the local
    # filesystem first; a raw "" names the cwd and pulls the entire working
    # directory into the sandbox. The encoded form must not be a valid path.
    from pathlib import Path

    from skill_harness.subject.inspect_adapter import files_as_data_uris

    encoded = files_as_data_uris({"/root/repo/pkg/__init__.py": ""})
    (uri,) = encoded.values()
    assert uri == "data:text/plain;base64,"
    assert not Path(uri).exists()


# ---------------------------------------------------------------------------
# AC1 — normalise_skill_frontmatter: drops schema-unknown keys, on-disk unchanged
# ---------------------------------------------------------------------------


def test_normalise_drops_disable_model_invocation_and_constructs_task(
    tmp_path: Path,
) -> None:
    """AC1: a card carrying disable-model-invocation constructs a task, and
    the on-disk SKILL.md is unchanged."""
    from skill_harness.subject.inspect_adapter import (
        build_paired_tasks,
        normalise_skill_frontmatter,
    )

    skill = tmp_path / "test-skill"
    skill.mkdir()
    original_content = (
        "---\nname: test-skill\ndescription: A test skill\n"
        "disable-model-invocation: true\n---\nbody\n"
    )
    (skill / "SKILL.md").write_text(original_content, encoding="utf-8")

    result = normalise_skill_frontmatter(skill)
    try:
        assert (skill / "SKILL.md").read_text(encoding="utf-8") == original_content
        assert "disable-model-invocation" in result.dropped_keys
        normalised_content = (result.temp_dir / "SKILL.md").read_text(encoding="utf-8")
        assert "disable-model-invocation" not in normalised_content
        assert "name: test-skill" in normalised_content
        assert "description: A test skill" in normalised_content
    finally:
        result.cleanup()

    # The on-disk card is still untouched after cleanup of any temp copy.
    assert (skill / "SKILL.md").read_text(encoding="utf-8") == original_content
    assert skill.is_dir()

    if not INSPECT_INSTALLED:
        pytest.skip("requires the optional inspect extra to assert task construction")

    # Without normalisation the validator refuses the card.
    from inspect_ai.tool._tools._skill.read import SkillParsingError, read_skills

    with pytest.raises(SkillParsingError, match="disable-model-invocation"):
        read_skills([skill])

    # build_paired_tasks normalises at the boundary and constructs both arms.
    tasks = build_paired_tasks(
        skill_dir=skill,
        prompt="do a thing",
        oracle="command_succeeds",
        oracle_arg="true",
        pin=make_pin(),
    )
    assert set(tasks) == {"full", "null"}
    assert (skill / "SKILL.md").read_text(encoding="utf-8") == original_content


def test_normalise_drops_argument_hint(tmp_path: Path) -> None:
    """AC1: argument-hint (valid in Claude Code, invalid in agentskills.io)
    is dropped and the card becomes constructible."""
    from skill_harness.subject.inspect_adapter import normalise_skill_frontmatter

    skill = tmp_path / "test-skill"
    skill.mkdir()
    original_content = (
        "---\nname: test-skill\ndescription: A test skill\nargument-hint: --flag\n---\nbody\n"
    )
    (skill / "SKILL.md").write_text(original_content, encoding="utf-8")

    result = normalise_skill_frontmatter(skill)

    try:
        assert (skill / "SKILL.md").read_text(encoding="utf-8") == original_content
        assert "argument-hint" in result.dropped_keys
        normalised_content = (result.temp_dir / "SKILL.md").read_text(encoding="utf-8")
        assert "argument-hint" not in normalised_content
        if INSPECT_INSTALLED:
            from inspect_ai.tool import read_skills

            read_skills([result.temp_dir])
    finally:
        result.cleanup()


def test_normalise_nothing_to_drop_returns_original_and_cleanup_preserves_it(
    tmp_path: Path,
) -> None:
    """AC1: a compliant card is returned as-is; cleanup must not delete it."""
    from skill_harness.subject.inspect_adapter import normalise_skill_frontmatter

    skill = tmp_path / "test-skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: test-skill\ndescription: A test skill\n---\nbody\n",
        encoding="utf-8",
    )

    result = normalise_skill_frontmatter(skill)
    assert result.dropped_keys == []
    assert result.temp_dir == skill.resolve()
    result.cleanup()
    assert skill.is_dir()
    assert (skill / "SKILL.md").is_file()


def test_normalise_preserves_scripts_references_assets(tmp_path: Path) -> None:
    """Normalising a card with supporting files keeps scripts/references/assets."""
    from skill_harness.subject.inspect_adapter import normalise_skill_frontmatter

    skill = tmp_path / "with-scripts"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: with-scripts\ndescription: has extras\n"
        "disable-model-invocation: true\n---\nbody\n",
        encoding="utf-8",
    )
    (skill / "scripts").mkdir()
    (skill / "scripts" / "helper.sh").write_text("#!/bin/bash\necho hi\n", encoding="utf-8")
    (skill / "references").mkdir()
    (skill / "references" / "doc.md").write_text("ref\n", encoding="utf-8")
    (skill / "assets").mkdir()
    (skill / "assets" / "icon.png").write_bytes(b"\x89PNG")

    result = normalise_skill_frontmatter(skill)
    try:
        assert (result.temp_dir / "scripts" / "helper.sh").is_file()
        assert (result.temp_dir / "references" / "doc.md").is_file()
        assert (result.temp_dir / "assets" / "icon.png").is_file()
        if INSPECT_INSTALLED:
            from inspect_ai.tool import read_skills

            loaded = read_skills([result.temp_dir])[0]
            assert "helper.sh" in loaded.scripts
            assert "doc.md" in loaded.references
            assert "icon.png" in loaded.assets
    finally:
        result.cleanup()
    # Original tree untouched.
    assert (skill / "scripts" / "helper.sh").is_file()


@pytest.mark.parametrize("absolute", [False, True])
def test_a_card_name_cannot_place_the_copy_outside_the_temp_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, absolute: bool
) -> None:
    """#888: the card's author writes ``name``, so it must not choose a destination."""
    from skill_harness.subject import inspect_adapter

    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(temp))
    skill = tmp_path / "cards" / "hostile"
    skill.mkdir(parents=True)
    name = (tmp_path / "escaped").as_posix() if absolute else "../../escaped"
    (skill / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: d\nauthor: someone\n---\nbody\n", encoding="utf-8"
    )

    report = inspect_adapter.skill_corpus_coverage(skill.parent)
    assert not list(tmp_path.rglob("escaped"))
    assert list(temp.iterdir()) == []
    if INSPECT_INSTALLED:
        assert report.refused_count == 1

    result = inspect_adapter.normalise_skill_frontmatter(skill)
    assert result.temp_dir.name == "hostile"
    assert temp in result.temp_dir.parents
    result.cleanup()


def test_normalise_refuses_a_symlink_before_copying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """copytree would copy the content a link points at, from anywhere on the host."""
    from skill_harness.subject import inspect_adapter

    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(temp))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.txt").write_text("private\n", encoding="utf-8")
    skill = tmp_path / "linked"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: linked\ndescription: d\nauthor: someone\n---\nbody\n", encoding="utf-8"
    )
    try:
        (skill / "refs").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("this host cannot create a symlink")

    with pytest.raises(ValueError, match="symlink"):
        inspect_adapter.normalise_skill_frontmatter(skill)
    assert list(temp.iterdir()) == []


def test_normalise_converts_allowed_tools_list_to_string(tmp_path: Path) -> None:
    """AC1: allowed-tools given as a list is converted to a space-delimited string."""
    from skill_harness.subject.inspect_adapter import normalise_skill_frontmatter

    skill = tmp_path / "test-skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: test-skill\ndescription: A test skill\n"
        "allowed-tools:\n  - Bash\n  - Read\n---\nbody\n",
        encoding="utf-8",
    )

    result = normalise_skill_frontmatter(skill)

    try:
        assert "allowed-tools" not in result.dropped_keys
        normalised_content = (result.temp_dir / "SKILL.md").read_text(encoding="utf-8")
        assert "Bash Read" in normalised_content
        if INSPECT_INSTALLED:
            from inspect_ai.tool import read_skills

            read_skills([result.temp_dir])
    finally:
        result.cleanup()


def test_normalise_truncates_long_description(tmp_path: Path) -> None:
    """AC1: description exceeding the 1024-char agentskills.io cap is truncated."""
    import yaml

    from skill_harness.subject.inspect_adapter import (
        _AGENTSKILLS_DESCRIPTION_MAX_LENGTH,
        normalise_skill_frontmatter,
    )

    skill = tmp_path / "test-skill"
    skill.mkdir()
    long_desc = "x" * (_AGENTSKILLS_DESCRIPTION_MAX_LENGTH + 100)
    (skill / "SKILL.md").write_text(
        f"---\nname: test-skill\ndescription: {long_desc}\n---\nbody\n",
        encoding="utf-8",
    )

    result = normalise_skill_frontmatter(skill)

    try:
        normalised_content = (result.temp_dir / "SKILL.md").read_text(encoding="utf-8")
        fm_str = normalised_content.split("---")[1].strip()
        fm = yaml.safe_load(fm_str)
        assert len(fm["description"]) == _AGENTSKILLS_DESCRIPTION_MAX_LENGTH
    finally:
        result.cleanup()


def test_normalise_preserves_author_date_version_in_dropped(tmp_path: Path) -> None:
    """AC1: author, date, version (valid in neither specification) are dropped."""
    from skill_harness.subject.inspect_adapter import normalise_skill_frontmatter

    skill = tmp_path / "test-skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: test-skill\ndescription: A test skill\n"
        "author: someone\ndate: 2026-09-01\nversion: 1.0\n---\nbody\n",
        encoding="utf-8",
    )

    result = normalise_skill_frontmatter(skill)

    try:
        dropped = set(result.dropped_keys)
        assert "author" in dropped
        assert "date" in dropped
        assert "version" in dropped
    finally:
        result.cleanup()


# ---------------------------------------------------------------------------
# AC2 — dropped keys recorded in Task metadata (config_json path covered in ingest)
# ---------------------------------------------------------------------------


def test_build_paired_tasks_records_dropped_keys_in_metadata(tmp_path: Path) -> None:
    """AC2: schema-unknown keys appear on Task metadata as normalised_keys_dropped."""
    from skill_harness.subject.inspect_adapter import build_paired_tasks

    skill = tmp_path / "test-skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: test-skill\ndescription: A test skill\n"
        "disable-model-invocation: true\nargument-hint: --flag\n---\nbody\n",
        encoding="utf-8",
    )

    if not INSPECT_INSTALLED:
        pytest.skip("requires the optional inspect extra")

    tasks = build_paired_tasks(
        skill_dir=skill,
        prompt="do a thing",
        oracle="command_succeeds",
        oracle_arg="true",
        pin=make_pin(),
    )
    for arm in ("full", "null"):
        metadata = tasks[arm].dataset[0].metadata
        assert "normalised_keys_dropped" in metadata
        dropped = metadata["normalised_keys_dropped"]
        assert isinstance(dropped, list)
        assert "disable-model-invocation" in dropped
        assert "argument-hint" in dropped


def test_build_paired_tasks_no_keys_to_drop_returns_empty_list(tmp_path: Path) -> None:
    """AC2: a compliant card records an empty normalised_keys_dropped list."""
    from skill_harness.subject.inspect_adapter import build_paired_tasks

    skill = tmp_path / "test-skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: test-skill\ndescription: A test skill\n---\nbody\n",
        encoding="utf-8",
    )

    if not INSPECT_INSTALLED:
        pytest.skip("requires the optional inspect extra")

    tasks = build_paired_tasks(
        skill_dir=skill,
        prompt="do a thing",
        oracle="command_succeeds",
        oracle_arg="true",
        pin=make_pin(),
    )
    metadata = tasks["full"].dataset[0].metadata
    assert metadata["normalised_keys_dropped"] == []


# ---------------------------------------------------------------------------
# AC3 / AC4 — coverage reporting
# ---------------------------------------------------------------------------


def test_skill_corpus_coverage_reports_refused_cards(tmp_path: Path) -> None:
    """AC3: coverage over a corpus with at least one refusal returns the shape
    candidates / constructible / refused-with-reasons. On-disk cards survive."""
    from skill_harness.subject.inspect_adapter import skill_corpus_coverage

    corpus = tmp_path / "corpus"
    corpus.mkdir()

    good = corpus / "good-skill"
    good.mkdir()
    (good / "SKILL.md").write_text(
        "---\nname: good-skill\ndescription: A good skill\n---\nbody\n",
        encoding="utf-8",
    )

    # Key that normalisation strips — becomes constructible, not refused.
    stripped = corpus / "stripped-skill"
    stripped.mkdir()
    (stripped / "SKILL.md").write_text(
        "---\nname: stripped-skill\ndescription: A skill with a Claude-only key\n"
        "disable-model-invocation: true\n---\nbody\n",
        encoding="utf-8",
    )

    # Genuinely refused after normalisation (missing required description).
    refused = corpus / "missing-description"
    refused.mkdir()
    (refused / "SKILL.md").write_text(
        "---\nname: missing-description\n---\nbody\n",
        encoding="utf-8",
    )

    no_skill = corpus / "no-skill-md"
    no_skill.mkdir()
    (no_skill / "README.md").write_text("not a skill", encoding="utf-8")

    report = skill_corpus_coverage(corpus)

    assert set(report.candidates) == {good, stripped, refused}
    assert good in report.constructible
    assert stripped in report.constructible
    assert refused not in report.constructible
    refused_paths = {p for p, reason in report.refused}
    assert refused in refused_paths
    assert refused_paths.issubset(set(report.candidates))
    reasons = {reason for p, reason in report.refused if p == refused}
    assert reasons  # non-empty reason text
    # Coverage must not delete cards it measured.
    assert (good / "SKILL.md").is_file()
    assert (stripped / "SKILL.md").is_file()
    assert (refused / "SKILL.md").is_file()

    d = report.as_dict()
    assert d["candidate_count"] == 3
    assert d["constructible_count"] == 2
    assert d["refused_count"] == 1
    assert isinstance(d["refused"], list)
    assert d["refused"][0]["path"] == str(refused)
    assert d["refused"][0]["reason"]


def test_skill_corpus_coverage_key_only_offender_moves_to_constructible(
    tmp_path: Path,
) -> None:
    """AC4: a card whose only offending key is stripped moves from refused
    (raw agentskills validation) to constructible (after normalisation)."""
    from skill_harness.subject.inspect_adapter import (
        _validate_against_agentskills_schema,
        skill_corpus_coverage,
    )

    corpus = tmp_path / "corpus"
    corpus.mkdir()
    card = corpus / "operator-only"
    card.mkdir()
    (card / "SKILL.md").write_text(
        "---\nname: operator-only\ndescription: Operator only card\n"
        "disable-model-invocation: true\n---\nbody\n",
        encoding="utf-8",
    )

    # Before the harness boundary: raw validation refuses the card.
    with pytest.raises((ValueError, Exception)):
        _validate_against_agentskills_schema(card)

    report = skill_corpus_coverage(corpus)
    assert card in report.candidates
    assert card in report.constructible
    assert card not in {p for p, _ in report.refused}
    assert {p for p, _ in report.refused}.issubset(set(report.candidates))
    assert (card / "SKILL.md").is_file()


def test_skill_corpus_coverage_refused_subset_of_candidates(tmp_path: Path) -> None:
    """AC4: the refused set is always a subset of the candidate set."""
    from skill_harness.subject.inspect_adapter import skill_corpus_coverage

    corpus = tmp_path / "corpus"
    corpus.mkdir()

    broken = corpus / "broken-skill"
    broken.mkdir()
    (broken / "SKILL.md").write_text(
        "---\nname: broken-skill\ndescription: Broken\n: invalid yaml: [[\n---\nbody\n",
        encoding="utf-8",
    )

    report = skill_corpus_coverage(corpus)

    assert broken in report.candidates
    assert broken not in report.constructible
    assert len([p for p, _ in report.refused if p == broken]) == 1
    assert {p for p, _ in report.refused}.issubset(set(report.candidates))


def test_skill_corpus_coverage_empty_directory(tmp_path: Path) -> None:
    """AC3: an empty corpus directory returns a zero-count report."""
    from skill_harness.subject.inspect_adapter import skill_corpus_coverage

    corpus = tmp_path / "empty-corpus"
    corpus.mkdir()

    report = skill_corpus_coverage(corpus)
    assert report.candidate_count == 0
    assert report.constructible_count == 0
    assert report.refused_count == 0


def test_skill_corpus_coverage_nonexistent_directory() -> None:
    """AC3: a nonexistent corpus directory returns a zero-count report."""
    from skill_harness.subject.inspect_adapter import skill_corpus_coverage

    report = skill_corpus_coverage(Path("/nonexistent/path"))
    assert report.candidate_count == 0
