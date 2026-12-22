"""Render the process read (#612 item 2) for ``run process-read``."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path

from skill_harness.subject.process_read import (
    ArmRead,
    AssertionSet,
    Held,
    ProcessReadError,
    load_assertion_set,
    load_samples,
    paired_contrast,
    read_arm,
)

__all__ = ["process_read_report"]

_OUTCOME = {True: "pass", False: "fail", None: "unscored"}


def _arm_lines(arm: ArmRead, name: str, width: int) -> Iterator[str]:
    counts = arm.counts(name)
    cells = " ".join(
        f"{state.value}&{_OUTCOME[passed]}={count}"
        for (state, passed), count in sorted(
            arm.with_outcome(name).items(), key=lambda item: (item[0][0].value, str(item[0][1]))
        )
    )
    yield (
        f"  {arm.arm:<{width}}  epochs={len(arm.epochs)} "
        + " ".join(f"{state.value}={counts[state]}" for state in Held)
    )
    yield f"  {'':<{width}}  with outcome: {cells}"
    yield f"  {'':<{width}}  stream {arm.stream(name)}"


def _cost_cells(arm: ArmRead) -> Iterator[str]:
    for field in ("tool_calls", "output_tokens"):
        cost = arm.cost(field)
        if cost is None:
            yield f"{field}=not recorded"
            continue
        median, low, high, read = cost
        yield f"{field}={median:.10g} [{low}, {high}] epochs={read}"


def _contrast_line(treated: ArmRead, baseline: ArmRead, name: str) -> str:
    c = paired_contrast(treated, baseline, name)
    head = f"  {c.treated} - {c.baseline}: "
    pairs = c.both + c.treated_only + c.baseline_only + c.neither
    tail = (
        f"pairs={pairs} (both={c.both} {c.treated}_only={c.treated_only} "
        f"{c.baseline}_only={c.baseline_only} neither={c.neither}) "
        f"dropped_undecided={c.dropped_undecided}"
    )
    if c.delta is None or c.interval is None:
        return f"{head}no decided pair; {tail}"
    low, high = c.interval
    return f"{head}delta={c.delta:+.3f} 95% Newcombe paired [{low:+.3f}, {high:+.3f}] {tail}"


def _lines(
    path: Path,
    assertion_set: AssertionSet,
    arms: Mapping[str, ArmRead],
    contrasts: Sequence[tuple[str, str]],
) -> Iterator[str]:
    width = max(len(name) for name in arms)
    total = sum(len(arm.epochs) for arm in arms.values())
    yield f"process read: {path.name} {assertion_set.digest}"
    yield "A process read conditions no verdict and is never pooled with the outcome delta."
    yield "Arms are as assigned; no epoch is selected by whether the skill was invoked."
    for arm in arms.values():
        scorers = ", ".join(arm.scorers) or "none readable"
        yield f"{arm.arm}: outcome is the first scorer: {scorers}"
    yield "In-run cost per epoch, median [min, max]. Descriptive; no interval is computed."
    for arm in arms.values():
        yield f"  {arm.arm:<{width}}  " + " ".join(_cost_cells(arm))
    for assertion in assertion_set.assertions:
        yield ""
        yield f"{assertion.name} [{assertion.kind.value}] {assertion.pattern.pattern}"
        yield f"  claim: {assertion.claim}"
        for arm in arms.values():
            yield from _arm_lines(arm, assertion.name, width)
        for treated, baseline in contrasts:
            yield _contrast_line(arms[treated], arms[baseline], assertion.name)
        if not any(arm.counts(assertion.name)[Held.HELD] for arm in arms.values()):
            yield (
                f"  never held in {total} epochs: the read cannot tell an arm that avoids "
                "this action from a task that never calls for it."
            )


def process_read_report(
    assertions_path: Path,
    arm_paths: Mapping[str, Sequence[Path]],
    contrasts: Sequence[tuple[str, str]],
) -> str:
    """Read every arm and return the report text.

    :raises ProcessReadError: On a refused assertion set, an empty arm, a
        contrast naming an undeclared arm, or arms of unequal length.
    """
    assertion_set = load_assertion_set(assertions_path)
    if not arm_paths:
        raise ProcessReadError("at least one --arm NAME=PATH is required")
    for pair in contrasts:
        for name in pair:
            if name not in arm_paths:
                raise ProcessReadError(f"contrast names arm {name!r}, which no --arm declares")
    arms = {
        name: read_arm(name, load_samples(paths), assertion_set)
        for name, paths in arm_paths.items()
    }
    return "\n".join(_lines(assertions_path, assertion_set, arms, contrasts))
