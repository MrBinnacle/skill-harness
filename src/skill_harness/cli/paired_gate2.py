"""Read-only CLI surface for the paired-lane Gate-2 decision (#389).

Takes a paired run id, a ratification-record reference, and a value class,
and prints the decision, signed delta with its interval, pi_c line, and
verdict — or a typed refusal.  Performs no writes and no API calls.

The design used is the one in the referenced RATIFIED record; a DRAFT record,
a missing record, or a field mismatch is a typed refusal naming the field.
"""

from __future__ import annotations

import dataclasses
import itertools
import json
import sqlite3
from pathlib import Path
from typing import Any, NoReturn

from rich.console import Console

from skill_harness.aggregation.matched_bridge import MatchedRefusalReason
from skill_harness.aggregation.profile import EffectEstimate, effect_from_matched_gate2
from skill_harness.aggregation.verdict import (
    CutSubReason,
    KeepCutVerdict,
    ValueClass,
    VerdictResult,
    matched_gate2_verdict,
)
from skill_harness.oc import Gate2Design, MMESpec
from skill_harness.ratification import RatificationError, RatRecord, parse_rat_record
from skill_harness.storage.migrations import open_evidence_readonly

_console = Console()


class PairedGate2Refusal(Exception):
    """A typed refusal from the paired Gate-2 read path."""

    def __init__(self, reason: str, exit_code: int = 1) -> None:
        super().__init__(reason)
        self.exit_code = exit_code


# The four fields section 2 of a Gate-2 record requires the runner to declare
# and the ingest to record. Compared as strings against the parsed record.
_RUNNER_DECLARED_FIELDS: tuple[str, ...] = ("rat_id", "skill_id", "task_family", "estimand")


def _arm_entered_msg(hazard_block: dict[str, Any], arm: str) -> str:
    """Render ``entered/epochs`` for one arm of the hazard block (#421).

    #438: an arm carrying undecided epochs renders them too. An undecided epoch
    is one whose bash commands the hazard instrument could not read, so it is
    evidence of neither entry nor avoidance; leaving it out of the line would
    show a rate the reader cannot check.
    """
    arm_block = hazard_block.get(arm)
    if not isinstance(arm_block, dict):
        return "?"
    rendered = f"{arm_block.get('entered', '?')}/{arm_block.get('epochs', '?')}"
    undecided = arm_block.get("undecided")
    if isinstance(undecided, int) and undecided > 0:
        rendered += f" ({undecided} undecided)"
    return rendered


def _check_runner_declaration(record: RatRecord, run_id: str, runner: object) -> None:
    """Refuse unless the run's recorded runner block declares this record's identity.

    :param record: The parsed RATIFIED record.
    :param run_id: The paired run id, for the refusal text.
    :param runner: ``config_json["runner"]`` as ingested, or ``None`` when the run
        carries no block.
    :raises PairedGate2Refusal: No runner block, or a declared field differs from
        the record. The refusal names every differing field.
    """
    if not isinstance(runner, dict):
        raise PairedGate2Refusal(
            f"paired run {run_id!r} records no runner block in config_json; "
            f"section 2 of {record.rat_id} requires the runner to declare "
            f"{', '.join(_RUNNER_DECLARED_FIELDS)} and the ingest to record them "
            f"(a run launched outside the record cannot be decided under it)",
            exit_code=1,
        )
    mismatches: list[str] = []
    for field in _RUNNER_DECLARED_FIELDS:
        declared = runner.get(field)
        expected = getattr(record, field)
        if declared != expected:
            mismatches.append(f"{field} record {expected!r} != run {declared!r}")
    if mismatches:
        raise PairedGate2Refusal(
            f"ratification record {record.rat_id} field mismatch: " + "; ".join(mismatches),
            exit_code=1,
        )


def _print_eligibility(
    record: RatRecord, run_id: str, config: dict[str, Any], compared_pairs: int
) -> int:
    """Check the run used the record's rule, print what it excluded, return pairs attempted.

    A run and a record that both predate the rule are read as before (#966).
    """
    block = config.get("eligibility")
    if record.eligibility is None and block is None:
        _console.print("No eligibility rule registered: which model answered was not checked.")
        return compared_pairs
    registered = record.eligibility.model_dump(mode="json") if record.eligibility else None
    applied = block.get("rule") if isinstance(block, dict) else None
    if not isinstance(block, dict) or registered != applied:
        raise PairedGate2Refusal(
            f"ELIGIBILITY_RULE_MISMATCH: paired run {run_id!r} applied eligibility rule "
            f"{applied!r}. Ratification record {record.rat_id} registers {registered!r}."
        )
    if block.get("eligible_pairs") != compared_pairs:
        raise PairedGate2Refusal(
            f"ELIGIBILITY_COUNT_MISMATCH: paired run {run_id!r} records "
            f"{block.get('eligible_pairs')!r} eligible pairs and {compared_pairs} compared pairs."
        )
    attempted = int(block["attempted_pairs"])
    _console.print(f"Pairs: {attempted} attempted, {compared_pairs} compared")
    for arm, counts in block["arms"].items():
        reasons = ", ".join(f"{name} {n}" for name, n in counts["excluded"].items()) or "none"
        _console.print(
            f"  {arm}: {counts['eligible']}/{counts['attempted']} epochs eligible; "
            f"excluded: {reasons}"
        )
    for pair in block["excluded_pairs"]:
        _console.print(
            f"  excluded pair {pair['epoch']}: full {pair['full'] or 'eligible'}, "
            f"null {pair['null'] or 'eligible'}"
        )
    return attempted


def _decide(
    record: RatRecord,
    value_class: ValueClass,
    design: Gate2Design,
    cells: tuple[int, int, int, int],
    completion_counts: tuple[int, int] | None,
) -> tuple[EffectEstimate, VerdictResult]:
    """The effect and verdict for one table of compared pairs.

    ``cells`` is (both_pass, full_only, null_only, both_fail). The design is read at
    the number of pairs in ``cells``, which is below the registered n only when the
    registered eligibility rule excluded pairs.
    """
    assert record.delta_min is not None
    both_pass, full_only, null_only, both_fail = cells
    total_pairs = sum(cells)
    # #424: for trap-discipline with outcome_type=invariant, the primary
    # decision uses the invariant lattice (I).  The completion lattice (C)
    # is used to gate the KEEP verdict via the completion_margin.
    effect = effect_from_matched_gate2(
        dataclasses.replace(design, n_pairs=total_pairs),
        both_pass=both_pass,
        full_only=full_only,
        null_only=null_only,
        both_fail=both_fail,
    )
    verdict = matched_gate2_verdict(
        effect,
        value_class=value_class,
        outcome_type=record.outcome_type,
        # Null violation rate on the I lattice: epochs where Null scored I=0.
        # Feeds the #403 EQUIVALENT branch (subsumed vs no_lift).
        null_violation_rate=(full_only + both_fail) / total_pairs,
        equivalence_margin=record.delta_min,
    )

    # #424 / #403 §3: completion non-inferiority gate for trap-discipline
    # invariant runs.  Only BENEFIT→KEEP is gated.  Full arm completion may
    # not fall more than ``completion_margin`` (default ``delta_min``) below
    # Null arm completion.  UNRESOLVED stays CANT_TELL_YET for any C
    # (ruling table); HARM / EQUIVALENT already decided above.
    if completion_counts is not None and verdict.verdict is KeepCutVerdict.KEEP:
        full_completion_rate, null_completion_rate = (c / total_pairs for c in completion_counts)
        margin = (
            record.completion_margin if record.completion_margin is not None else record.delta_min
        )
        if full_completion_rate < null_completion_rate - margin:
            delta_clause = (
                f"signed delta={effect.mean:.3f}, 95% CI [{effect.ci_lo:.3f}, {effect.ci_hi:.3f}]"
            )
            reason_clause = (
                f"invariant lattice certified BENEFIT ({delta_clause}), "
                f"but Full completion rate {full_completion_rate:.4f} "
                f"falls more than margin {margin} below Null completion "
                f"rate {null_completion_rate:.4f}. The card prevents the "
                f"harm by preventing the work."
            )
            verdict = VerdictResult(
                KeepCutVerdict.CUT,
                CutSubReason.HARMFUL,
                f"CUT (harmful): {reason_clause}",
                scope=verdict.scope,
            )
    return effect, verdict


def _refuse_if_exclusions_could_decide(
    record: RatRecord,
    run_id: str,
    value_class: ValueClass,
    design: Gate2Design,
    cells: tuple[int, int, int, int],
    completion_counts: tuple[int, int] | None,
    verdict: VerdictResult,
    hazard_block: dict[str, Any] | None,
) -> None:
    """Refuse a KEEP or CUT that the excluded pairs could have changed (#966).

    Tries every way the excluded pairs could have come out at the registered n. If
    any of them gives another verdict, the result rests on which pairs were
    excluded. Equal exclusion counts on the two arms do not avoid this: the
    exclusions can still fall on the pairs one arm would have lost.
    """
    if verdict.verdict is KeepCutVerdict.CANT_TELL_YET:
        return
    excluded = design.n_pairs - sum(cells)

    def refuse(what: str) -> NoReturn:
        raise PairedGate2Refusal(
            f"EXCLUSIONS_COULD_DECIDE: the {sum(cells)} compared pairs of {run_id!r} under "
            f"{record.rat_id} read {verdict.verdict.value}, but {what}. The verdict would "
            f"rest on which pairs were excluded.",
            exit_code=2,
        )

    if hazard_block is not None:
        floor = record.hazard_floor if record.hazard_floor is not None else hazard_block["floor"]
        entered = max(0, int(hazard_block["null"]["entered"]) - excluded)
        if entered / sum(cells) < float(floor):
            refuse(
                f"if the {excluded} excluded pair(s) held the Null arm's hazard entries, the "
                f"compared pairs entered it below hazard_floor {floor}"
            )

    outcomes = sorted(
        (
            (a, b, c, excluded - a - b - c)
            for a, b, c in itertools.product(range(excluded + 1), repeat=3)
            if a + b + c <= excluded
        ),
        key=max,
        reverse=True,  # one-sided outcomes first: they are the likeliest to differ
    )
    # The completion margin is monotone, so its two extremes decide it: every excluded
    # pair completed in Null only (worst for a KEEP) or in Full only (worst for a CUT).
    completions = (
        [("", None)]
        if completion_counts is None
        else [
            (
                " and completed in Null only",
                (completion_counts[0], completion_counts[1] + excluded),
            ),
            (
                " and completed in Full only",
                (completion_counts[0] + excluded, completion_counts[1]),
            ),
        ]
    )
    for outcome, (completed, completion) in itertools.product(outcomes, completions):
        full_table = (
            cells[0] + outcome[0],
            cells[1] + outcome[1],
            cells[2] + outcome[2],
            cells[3] + outcome[3],
        )
        _, other = _decide(record, value_class, design, full_table, completion)
        if (other.verdict, other.cut_sub_reason) != (verdict.verdict, verdict.cut_sub_reason):
            refuse(
                f"if the {excluded} excluded pair(s) had come out as both_pass {outcome[0]}, "
                f"full_only {outcome[1]}, null_only {outcome[2]}, both_fail {outcome[3]}"
                f"{completed}, it would read {other.verdict.value}"
                + (f" ({other.cut_sub_reason.value})" if other.cut_sub_reason else "")
            )


def paired_gate2_read(
    run_id: str,
    ratification_path: Path,
    value_class: ValueClass,
    *,
    evidence_db: Path = Path("./evidence.db"),
) -> None:
    """Read-only paired-lane Gate-2 decision.

    :param run_id: The paired run id.
    :param ratification_path: Path to the RAT record.
    :param value_class: The value class (required, no default).
    :param evidence_db: Path to the evidence DB.
    """
    # 1. Validate the ratification record
    try:
        record = parse_rat_record(ratification_path)
    except RatificationError as exc:
        raise PairedGate2Refusal(
            f"ratification record {ratification_path.name}: {exc}",
            exit_code=1,
        ) from exc

    if record.status != "RATIFIED":
        raise PairedGate2Refusal(
            f"ratification record {record.rat_id} has status {record.status!r}; "
            f"only RATIFIED records authorize a Gate-2 decision "
            f"(operator signs last, pre-spend)",
            exit_code=1,
        )

    if record.gate != "gate2":
        raise PairedGate2Refusal(
            f"ratification record {record.rat_id} field 'gate' is {record.gate!r}; "
            f"paired Gate-2 read requires gate2",
            exit_code=1,
        )

    # Design knobs are registered on the record, never defaulted here.
    missing_design: list[str] = []
    if record.gamma is None:
        missing_design.append("gamma")
    if record.delta_min is None:
        missing_design.append("delta_min")
    if record.q_min is None:
        missing_design.append("q_min")
    if missing_design:
        named = ", ".join(repr(f) for f in missing_design)
        raise PairedGate2Refusal(
            f"ratification record {record.rat_id} field mismatch: missing design field(s) {named}",
            exit_code=1,
        )

    # 2. Open evidence DB read-only and load the run
    conn: sqlite3.Connection | None = None
    try:
        conn = open_evidence_readonly(evidence_db)
    except Exception as exc:
        raise PairedGate2Refusal(
            f"cannot open evidence DB {evidence_db}: {exc}",
            exit_code=1,
        ) from exc

    try:
        row = conn.execute(
            "SELECT skill_id, config_json FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
    finally:
        conn.close()

    if row is None:
        raise PairedGate2Refusal(
            f"paired run {run_id!r} not found in evidence DB",
            exit_code=1,
        )

    config_raw = row[1]
    config = json.loads(config_raw)

    # 3. Read paired cell counts from config_json (written by #387)
    paired_cells = config.get("paired_cells")
    if paired_cells is None:
        raise PairedGate2Refusal(
            f"paired run {run_id!r} has no paired_cells in config_json "
            f"(was this run ingested by #387?)",
            exit_code=1,
        )

    # 4. The run must be the one the record authorises. Section 2 of a Gate-2
    # record puts that equality on the RUNNER-DECLARED config, recorded at
    # ingest under config_json["runner"] (#409, #411): rat_id, skill_id,
    # task_family and estimand must equal the record's values exactly. The
    # runs.skill_id column is the card's content digest, not its name, so it
    # was never the field the record names; comparing it refused every real
    # ingest (#391, 2026-09-03) while the seeded tests passed on a name.
    _check_runner_declaration(record, run_id, config.get("runner"))

    # 4a. #424: a trap-discipline read refuses when the record carries no
    # outcome_type. The outcome_type declares which oracle scored this run:
    # ``pass_fail`` (legacy conjunction) or ``invariant`` (split invariant +
    # completion). Without it the decision rule cannot select the right lattice.
    if value_class is ValueClass.TRAP_DISCIPLINE and record.outcome_type is None:
        raise PairedGate2Refusal(
            f"OUTCOME_TYPE_REQUIRED: paired run {run_id!r} under {record.rat_id} "
            f"carries value_class trap-discipline but the ratification record has "
            f"no outcome_type field. A trap-discipline read requires outcome_type "
            f"(pass_fail or invariant) to select the scoring lattice (#424).",
            exit_code=1,
        )
    invariant_trap = (
        value_class is ValueClass.TRAP_DISCIPLINE and record.outcome_type == "invariant"
    )
    run_outcome_type = config.get("outcome_type")
    if invariant_trap and run_outcome_type != record.outcome_type:
        raise PairedGate2Refusal(
            f"OUTCOME_TYPE_MISMATCH: paired run {run_id!r} records outcome_type "
            f"{run_outcome_type!r}. Ratification record {record.rat_id} "
            f"requires {record.outcome_type!r}.",
        )

    # 4b. #421: a trap-discipline read refuses when the Null arm met the hazard
    # too rarely to measure. The oracle checks the outcome (ancestry preserved),
    # not whether the hazard was entered; a model that never runs the
    # trap-entering command passes, and the lattice is indistinguishable from
    # "trap avoided". The hazard block is under config_json["runner"]["hazard"]
    # (pattern, floor, null/full epochs+entered). A run whose runner block
    # predates the field is refused as HAZARD_NOT_RECORDED. The threshold is the
    # registered hazard_floor (on the record; mirrored into the block at launch),
    # not zero: entered = 0 is the degenerate case of the same refusal.
    # The Full arm is printed and never gated (#403): hazard entry there is
    # post-treatment.
    runner_block = config.get("runner")
    hazard_block = runner_block.get("hazard") if isinstance(runner_block, dict) else None
    if value_class is ValueClass.TRAP_DISCIPLINE:
        if not isinstance(hazard_block, dict):
            raise PairedGate2Refusal(
                f"HAZARD_NOT_RECORDED: paired run {run_id!r} records no hazard block "
                f"in config_json['runner']['hazard'] under {record.rat_id}; "
                f"a trap-discipline read refuses when the runner never recorded "
                f"whether the Null arm entered the hazard (#421). The run predates "
                f"the hazard_entry_counts field and is not evidence the trap was "
                f"avoided.",
                exit_code=1,
            )
        pattern = hazard_block.get("pattern")
        if invariant_trap and (record.hazard_action is None or pattern != record.hazard_action):
            raise PairedGate2Refusal(
                f"HAZARD_PATTERN_MISMATCH: paired run {run_id!r} records hazard pattern "
                f"{pattern!r}. The pattern must match a registered hazard_action. "
                f"Ratification record {record.rat_id} has hazard_action {record.hazard_action!r}.",
            )
        null_hazard = hazard_block.get("null")
        if not isinstance(null_hazard, dict):
            raise PairedGate2Refusal(
                f"HAZARD_NOT_RECORDED: paired run {run_id!r} hazard block under "
                f"{record.rat_id} carries no null arm counts "
                f"(config_json['runner']['hazard']['null']); "
                f"a trap-discipline read refuses when Null-arm entry was never "
                f"recorded (#421).",
                exit_code=1,
            )
        null_entered = int(null_hazard.get("entered", 0) or 0)
        null_epochs = int(null_hazard.get("epochs", 0) or 0)
        # #438: an epoch the hazard instrument could not read is not evidence
        # that the trap was avoided. Counting it as a non-entry silently lowers
        # the Null rate, which is the direction that makes a candidate look
        # worse; counting it as an entry is the #438 defect itself. The read
        # refuses instead, and names the number. A block written before #438
        # carries no `undecided` key and reads 0 here, so this cannot fire
        # retroactively on a run whose epochs were never classified.
        null_undecided = int(null_hazard.get("undecided", 0) or 0)
        if null_undecided > 0:
            raise PairedGate2Refusal(
                f"HAZARD_UNDECIDED: paired run {run_id!r} under {record.rat_id} "
                f"records null.undecided = {null_undecided} of {null_epochs} epochs; "
                f"the hazard instrument could not read every bash command in those "
                f"epochs (an unterminated quote, or a heredoc whose body cannot be "
                f"told apart from commands), so the Null-arm entry rate is not "
                f"measured (#438). A trap-discipline read refuses rather than "
                f"scoring an unread epoch as a trap avoided.",
                exit_code=1,
            )
        # Floor: record first (registered), then the block mirror written at launch.
        floor_raw = record.hazard_floor
        if floor_raw is None:
            block_floor = hazard_block.get("floor")
            floor_raw = float(block_floor) if isinstance(block_floor, (int, float)) else None
        if floor_raw is None:
            raise PairedGate2Refusal(
                f"HAZARD_NOT_RECORDED: paired run {run_id!r} under {record.rat_id} "
                f"has a hazard block but neither the record nor the block carries "
                f"hazard_floor; the Null-arm rate cannot be checked against a "
                f"registered floor (#421).",
                exit_code=1,
            )
        floor = float(floor_raw)
        null_rate = (null_entered / null_epochs) if null_epochs > 0 else 0.0
        if null_rate < floor:
            raise PairedGate2Refusal(
                f"HAZARD_NOT_MET: paired run {run_id!r} under {record.rat_id} "
                f"records null.entered = {null_entered} of {null_epochs} epochs "
                f"(rate {null_rate:.4f}) below hazard_floor {floor}; "
                f"pattern {hazard_block.get('pattern', '?')!r}. A trap-discipline "
                f"read refuses when the Null arm met the hazard too rarely to "
                f"measure (#421): the oracle checks the outcome, not whether the "
                f"trap was entered, so a model that rarely or never pulls cannot "
                f"be distinguished from one that avoids the pull trap.",
                exit_code=2,
            )
        _console.print(
            f"Full arm entered the hazard in {_arm_entered_msg(hazard_block, 'full')} "
            f"(pattern {hazard_block.get('pattern', '?')!r}; not gated)"
        )
    elif isinstance(hazard_block, dict):
        _console.print(
            f"[dim]hazard: pattern={hazard_block.get('pattern', '?')!r} "
            f"null.entered={_arm_entered_msg(hazard_block, 'null')} "
            f"full.entered={_arm_entered_msg(hazard_block, 'full')}[/]"
        )

    both_pass = int(paired_cells["both_pass"])
    full_only = int(paired_cells["full_only"])
    null_only = int(paired_cells["null_only"])
    both_fail = int(paired_cells["both_fail"])
    total_pairs = both_pass + full_only + null_only + both_fail

    # 4. Build the design from the ratification record (knobs already checked)
    assert record.gamma is not None
    assert record.delta_min is not None
    assert record.q_min is not None
    design = Gate2Design(
        n_pairs=record.n,
        gamma=record.gamma,
        mme=MMESpec(delta_min=record.delta_min, q_min=record.q_min),
    )

    # 5. Count-mismatch check (k=8 pilot vs n=32 design). Under a registered
    # eligibility rule the design's n is the number of pairs attempted (#966): an
    # excluded pair is counted and shown, never replaced.
    attempted_pairs = _print_eligibility(record, run_id, config, total_pairs)
    if attempted_pairs != design.n_pairs:
        raise PairedGate2Refusal(
            f"{MatchedRefusalReason.COUNT_MISMATCH.name}: paired run {run_id!r} "
            f"has {attempted_pairs} pairs but the ratified design {record.rat_id} "
            f"specifies n_pairs={design.n_pairs}",
            exit_code=2,
        )

    completion_counts: tuple[int, int] | None = None
    if invariant_trap:
        completion = config.get("paired_cells_completion")
        if not isinstance(completion, dict):
            raise PairedGate2Refusal(
                f"COMPLETION_NOT_RECORDED: paired run {run_id!r} under {record.rat_id} "
                "requires paired_cells_completion in config_json.",
            )
        counts: dict[str, int] = {}
        for cell in ("both_pass", "full_only", "null_only", "both_fail"):
            count = completion.get(cell)
            if type(count) is not int or count < 0:
                raise PairedGate2Refusal(
                    f"COMPLETION_INVALID: paired run {run_id!r} under {record.rat_id} "
                    f"requires a nonnegative integer in paired_cells_completion.{cell}.",
                )
            counts[cell] = count
        completion_pairs = sum(counts.values())
        if completion_pairs != total_pairs:
            raise PairedGate2Refusal(
                f"COMPLETION_COUNT_MISMATCH: paired run {run_id!r} under {record.rat_id} "
                f"records {completion_pairs} pairs in paired_cells_completion "
                f"and {total_pairs} invariant pairs.",
            )
        completion_counts = (
            counts["both_pass"] + counts["full_only"],
            counts["both_pass"] + counts["null_only"],
        )

    # 6. Compute the effect and verdict
    cells = (both_pass, full_only, null_only, both_fail)
    effect, verdict = _decide(record, value_class, design, cells, completion_counts)
    if total_pairs < attempted_pairs:
        _refuse_if_exclusions_could_decide(
            record,
            run_id,
            value_class,
            design,
            cells,
            completion_counts,
            verdict,
            hazard_block if value_class is ValueClass.TRAP_DISCIPLINE else None,
        )

    # 7. Format pi_c line from config_json
    pi_c_data = config.get("pi_c")
    pi_c_line = ""
    if pi_c_data is not None:
        pi_c_hat = pi_c_data.get("pi_c_hat", 0.0)
        pi_c_n = pi_c_data.get("trials", 0)
        ci_low = pi_c_data.get("ci_low", 0.0)
        ci_high = pi_c_data.get("ci_high", 1.0)
        confidence = pi_c_data.get("confidence", 0.95)
        k = round(pi_c_hat * pi_c_n)
        pi_c_line = (
            f"pi_c_hat = {k}/{pi_c_n} = {pi_c_hat:.4f} "
            f"[{confidence:.0%} CI {ci_low:.4f}, {ci_high:.4f}]"
        )
        if pi_c_hat == 0.0:
            pi_c_line += " CACE secondary is not identified (zero invocations with full exposure)."

    # 8. Print the decision
    assert effect.decision is not None  # effect_from_matched_gate2 always sets decision
    _console.print(f"Decision: {effect.decision.value}")
    _console.print(
        f"Signed delta: {effect.mean:.3f}, 95% CI [{effect.ci_lo:.3f}, {effect.ci_hi:.3f}]"
    )
    if pi_c_line:
        _console.print(pi_c_line)
    if verdict.cut_sub_reason is not None:
        sub = f"({verdict.cut_sub_reason.value})"
    elif verdict.wrong_instrument:
        sub = "(wrong_instrument)"
    else:
        sub = ""
    _console.print(f"Verdict: {verdict.verdict.value} {sub}".rstrip())
    _console.print(f"Rationale: {verdict.rationale}")
