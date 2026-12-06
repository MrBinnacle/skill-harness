"""Process read (#612 item 2): named assertions over an epoch's trace, per assigned arm.

The outcome oracle reads the last node of ``skill -> process -> outcome``. A
process assertion reads the node before it: a named, program-checked predicate
over the tool calls of one epoch. :func:`hazard_entry_counts` was the first such
predicate and the cue timer in :mod:`skill_harness.subject.trajectory` the
second; this module is the general form, so a third does not need its own script.

The read is by assigned arm. It never selects epochs by whether the skill was
invoked, because invocation happens after assignment. It conditions no verdict,
and a process count is never pooled with an outcome count.

An assertion set is a TOML file, frozen before the logs are read; its digest is
printed with every read so a record can show which came first. Each assertion
carries seeded commands it must hold on and must not hold on, checked at load,
so a pattern that cannot fire is refused instead of reporting zero (#507).
"""

from __future__ import annotations

import hashlib
import json
import re
import statistics
import tomllib
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from glob import glob
from pathlib import Path
from typing import Any

from skill_harness.oc.crosschecks import newcombe_interval
from skill_harness.subject.ingest import EvalLogIngestError, _score_to_float, _sum_usage
from skill_harness.subject.paired_launch import (
    HAZARD_BASH_TOOL,
    HazardVerdict,
    classify_hazard_command,
)

__all__ = [
    "ArmRead",
    "AssertionKind",
    "AssertionSet",
    "Contrast",
    "EpochRead",
    "Held",
    "ProcessAssertion",
    "ProcessReadError",
    "evaluate_epoch",
    "load_assertion_set",
    "load_samples",
    "paired_contrast",
    "read_arm",
]


class ProcessReadError(ValueError):
    """An assertion set, an arm or a contrast the process read refuses."""


class AssertionKind(StrEnum):
    """What an assertion's pattern is matched against.

    ``bash_command`` matches each normalised simple command of each bash tool
    call, the surface ``hazard_action`` uses. ``tool_call`` matches the text
    ``<function> <arguments as sorted JSON>`` of every tool call.
    """

    BASH_COMMAND = "bash_command"
    TOOL_CALL = "tool_call"


class Held(StrEnum):
    """One assertion's state in one epoch.

    ``undecided`` means no command matched and at least one bash command could
    not be read, so absence is not established.
    """

    HELD = "held"
    NOT_HELD = "not_held"
    UNDECIDED = "undecided"


@dataclass(frozen=True)
class ProcessAssertion:
    """One named predicate and the card claim it was written against."""

    name: str
    kind: AssertionKind
    pattern: re.Pattern[str]
    claim: str


@dataclass(frozen=True)
class AssertionSet:
    """A frozen set of assertions. ``digest`` is the SHA-256 of the file's bytes."""

    assertions: tuple[ProcessAssertion, ...]
    digest: str


@dataclass(frozen=True)
class EpochRead:
    """One epoch: each assertion's state, and whether the outcome oracle passed.

    ``passed`` reads the epoch's first scorer, named in ``scorer``. Both are
    ``None`` when the epoch carries no readable score. ``tool_calls`` counts
    every tool call in the trace. ``output_tokens`` sums the log's recorded
    model usage, and is ``None`` when the log records none.
    """

    held: Mapping[str, Held]
    passed: bool | None
    scorer: str | None
    tool_calls: int
    output_tokens: int | None


_STREAM = {Held.HELD: "1", Held.NOT_HELD: "0", Held.UNDECIDED: "?"}


@dataclass(frozen=True)
class ArmRead:
    """Every epoch of one assigned arm, in log order."""

    arm: str
    epochs: tuple[EpochRead, ...]

    @property
    def scorers(self) -> tuple[str, ...]:
        """The scorer names behind ``passed``, sorted. More than one means a mixed arm."""
        return tuple(sorted({epoch.scorer for epoch in self.epochs if epoch.scorer}))

    def cost(self, field: str) -> tuple[float, int, int, int] | None:
        """Median, minimum, maximum and epoch count of one in-run cost field.

        Epochs whose log does not record the field are left out and show in the
        count. ``None`` when no epoch records it.
        """
        values = [v for epoch in self.epochs if (v := getattr(epoch, field)) is not None]
        if not values:
            return None
        return statistics.median(values), min(values), max(values), len(values)

    def counts(self, name: str) -> dict[Held, int]:
        tally = Counter(epoch.held[name] for epoch in self.epochs)
        return {state: tally[state] for state in Held}

    def stream(self, name: str) -> str:
        """Per-epoch states in log order: ``1`` held, ``0`` not held, ``?`` undecided."""
        return "".join(_STREAM[epoch.held[name]] for epoch in self.epochs)

    def with_outcome(self, name: str) -> dict[tuple[Held, bool | None], int]:
        """Epoch counts by (assertion state, outcome passed); empty cells omitted."""
        return dict(Counter((epoch.held[name], epoch.passed) for epoch in self.epochs))


@dataclass(frozen=True)
class Contrast:
    """Treated minus baseline held rate for one assertion, over paired epochs.

    ``interval`` is the Newcombe (1998) method-10 paired interval at its default
    level, or ``None`` when every pair was dropped as undecided.
    """

    assertion: str
    treated: str
    baseline: str
    both: int
    treated_only: int
    baseline_only: int
    neither: int
    dropped_undecided: int
    delta: float | None
    interval: tuple[float, float] | None


def _render_call(call: object) -> str:
    arguments = getattr(call, "arguments", None)
    rendered = json.dumps(arguments, sort_keys=True, default=str)
    return f"{getattr(call, 'function', '')} {rendered}"


def _bash_command(call: object) -> str | None:
    arguments = getattr(call, "arguments", None)
    if getattr(call, "parse_error", None) is not None or not isinstance(arguments, Mapping):
        return None
    command = arguments.get("command")
    return command if isinstance(command, str) else None


def _state_on_bash(pattern: re.Pattern[str], commands: Iterable[str | None]) -> Held:
    verdicts = {
        HazardVerdict.UNDECIDED if command is None else classify_hazard_command(command, pattern)
        for command in commands
    }
    if HazardVerdict.ENTERED in verdicts:
        return Held.HELD
    return Held.UNDECIDED if HazardVerdict.UNDECIDED in verdicts else Held.NOT_HELD


def _state_on_calls(pattern: re.Pattern[str], rendered: Iterable[str]) -> Held:
    return Held.HELD if any(pattern.search(text) for text in rendered) else Held.NOT_HELD


def evaluate_epoch(
    messages: Iterable[object], assertions: Sequence[ProcessAssertion]
) -> dict[str, Held]:
    """Read every assertion from one epoch's messages.

    :param messages: One epoch's messages, duck-typed on ``tool_calls`` whose
        items carry ``function`` and ``arguments``.
    """
    calls = tuple(
        call for message in messages for call in getattr(message, "tool_calls", None) or ()
    )
    commands = tuple(
        _bash_command(call)
        for call in calls
        if str(getattr(call, "function", "")).lower() == HAZARD_BASH_TOOL
    )
    rendered = tuple(_render_call(call) for call in calls)
    return {
        assertion.name: (
            _state_on_bash(assertion.pattern, commands)
            if assertion.kind is AssertionKind.BASH_COMMAND
            else _state_on_calls(assertion.pattern, rendered)
        )
        for assertion in assertions
    }


def _seeded_state(assertion: ProcessAssertion, text: str) -> Held:
    if assertion.kind is AssertionKind.BASH_COMMAND:
        return _state_on_bash(assertion.pattern, (text,))
    return _state_on_calls(assertion.pattern, (text,))


def _seeds(entry: Mapping[str, object], field: str, where: str) -> tuple[str, ...]:
    seeds = entry.get(field)
    if (
        not isinstance(seeds, list)
        or not seeds
        or not all(isinstance(seed, str) and seed for seed in seeds)
    ):
        raise ProcessReadError(f"{where}: {field} must be a non-empty list of strings")
    return tuple(seeds)


def _parse_assertion(entry: object, where: str) -> ProcessAssertion:
    if not isinstance(entry, dict):
        raise ProcessReadError(f"{where}: each assertion must be a table")
    name, claim, raw = entry.get("name"), entry.get("claim"), entry.get("pattern")
    if not isinstance(name, str) or not name.strip():
        raise ProcessReadError(f"{where}: name must be a non-empty string")
    where = f"{where} {name!r}"
    if not isinstance(claim, str) or not claim.strip():
        raise ProcessReadError(
            f"{where}: claim must quote the card or task text the assertion reads"
        )
    try:
        kind = AssertionKind(str(entry.get("kind")))
    except ValueError as exc:
        kinds = ", ".join(k.value for k in AssertionKind)
        raise ProcessReadError(f"{where}: kind must be one of {kinds}") from exc
    try:
        pattern = re.compile(raw) if isinstance(raw, str) else None
    except re.error as exc:
        raise ProcessReadError(f"{where}: pattern is not a regular expression: {exc}") from exc
    if pattern is None:
        raise ProcessReadError(f"{where}: pattern must be a regular expression string")
    if pattern.search("") is not None:
        raise ProcessReadError(f"{where}: pattern matches the empty string, so it cannot fail")
    assertion = ProcessAssertion(name=name, kind=kind, pattern=pattern, claim=claim)
    for seed in _seeds(entry, "fires_on", where):
        if _seeded_state(assertion, seed) is not Held.HELD:
            raise ProcessReadError(f"{where}: did not hold on its fires_on seed {seed!r}")
    for seed in _seeds(entry, "silent_on", where):
        if _seeded_state(assertion, seed) is not Held.NOT_HELD:
            raise ProcessReadError(f"{where}: held on, or could not read, silent_on {seed!r}")
    return assertion


def load_assertion_set(path: Path) -> AssertionSet:
    """Parse and self-check an assertion set.

    :raises ProcessReadError: If the file is malformed, a name repeats, or a
        pattern fails its own seeded positive or negative.
    """
    data = path.read_bytes()
    try:
        entries = tomllib.loads(data.decode("utf-8")).get("assertion")
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise ProcessReadError(f"{path.name}: not a TOML file: {exc}") from exc
    if not isinstance(entries, list) or not entries:
        raise ProcessReadError(f"{path.name}: no assertion is declared")
    assertions = tuple(_parse_assertion(entry, path.name) for entry in entries)
    names = [assertion.name for assertion in assertions]
    if len(set(names)) != len(names):
        raise ProcessReadError(f"{path.name}: duplicate assertion name in {names}")
    return AssertionSet(assertions, "sha256:" + hashlib.sha256(data).hexdigest())


def _outcome(sample: object) -> tuple[bool | None, str | None]:
    scores = getattr(sample, "scores", None)
    if not scores:
        return None, None
    scorer, score = next(iter(scores.items()))
    try:
        return _score_to_float(score.value, Path("process-read")) == 1.0, str(scorer)
    except EvalLogIngestError:
        return None, None


def _read_epoch(sample: object, assertion_set: AssertionSet) -> EpochRead:
    messages = tuple(getattr(sample, "messages", None) or ())
    return EpochRead(
        evaluate_epoch(messages, assertion_set.assertions),
        *_outcome(sample),
        tool_calls=sum(len(getattr(m, "tool_calls", None) or ()) for m in messages),
        output_tokens=_sum_usage(getattr(sample, "model_usage", None) or {}).output_tokens,
    )


def read_arm(arm: str, samples: Iterable[object], assertion_set: AssertionSet) -> ArmRead:
    """Read every assertion from every epoch of one arm.

    :param samples: The arm's epochs in order, duck-typed on ``messages`` and
        ``scores``.
    :raises ProcessReadError: If the arm holds no epochs. A count over nothing
        is not a zero.
    """
    epochs = tuple(_read_epoch(sample, assertion_set) for sample in samples)
    if not epochs:
        raise ProcessReadError(f"arm {arm!r} holds no epochs")
    return ArmRead(arm, epochs)


def paired_contrast(treated: ArmRead, baseline: ArmRead, name: str) -> Contrast:
    """Pair the two arms' epochs in log order and difference their held rates.

    The caller declares the pairing by asking for the contrast; this function
    checks only that the arms are the same length. A pair with an undecided
    side is dropped and counted.

    :raises ProcessReadError: If the arms differ in epoch count.
    """
    if len(treated.epochs) != len(baseline.epochs):
        raise ProcessReadError(
            f"cannot pair {treated.arm!r} with {baseline.arm!r}: "
            f"{len(treated.epochs)} and {len(baseline.epochs)} epochs"
        )
    pairs = [
        (t.held[name], b.held[name]) for t, b in zip(treated.epochs, baseline.epochs, strict=True)
    ]
    table = Counter(pairs)
    cells = (
        table[(Held.HELD, Held.HELD)],
        table[(Held.HELD, Held.NOT_HELD)],
        table[(Held.NOT_HELD, Held.HELD)],
        table[(Held.NOT_HELD, Held.NOT_HELD)],
    )
    kept = sum(cells)
    return Contrast(
        name,
        treated.arm,
        baseline.arm,
        *cells,
        dropped_undecided=len(pairs) - kept,
        delta=(cells[1] - cells[2]) / kept if kept else None,
        interval=newcombe_interval(*cells) if kept else None,
    )


def load_samples(paths: Sequence[Path]) -> Iterator[Any]:
    """Yield every sample of every Inspect ``.eval`` log under ``paths``, in sorted order.

    A directory contributes every ``.eval`` file beneath it, and a path may be
    a glob pattern.

    :raises ProcessReadError: If the ``[inspect]`` extra is not installed or a
        path holds no log.
    """
    logs: list[Path] = []
    for path in paths:
        found = sorted(path.rglob("*.eval") if path.is_dir() else map(Path, glob(str(path))))
        if not found:
            raise ProcessReadError(f"{path}: holds no .eval log")
        logs.extend(found)

    # shortcut: Inspect logs only; a Pi run needs its own loader once one is process-read.
    try:
        from inspect_ai.log import read_eval_log
    except ImportError as exc:  # pragma: no cover -- exercised only sans extra
        raise ProcessReadError(
            'reading .eval logs requires the optional extra: pip install "skill-harness[inspect]"'
        ) from exc

    for log_path in logs:
        yield from read_eval_log(str(log_path)).samples or []
