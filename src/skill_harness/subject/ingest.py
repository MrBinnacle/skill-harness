"""Evidence-store write path for paired Inspect ``.eval`` logs (v0.2).

Bridges the agentic subject layer to the append-only evidence store: parse a
Full/Null pair of Inspect eval logs, then write run + samples + Tier-1 outcome
verdicts through the existing repository machinery, with the harness-pin
evidence-admissibility check applied AT WRITE TIME (locked evidence model — the
``admissibility_state`` column is a snapshot, never recomputed at read time).

Design constraints:

- Parsing (``parse_eval_log``) needs the optional ``[inspect]`` extra and is
  lazily imported. Writing (``write_paired_evidence``) is pure stdlib + the
  storage layer, so the entire evidence-admissibility/pairing logic is testable in the
  default dev/CI environment (same split as ``inspect_adapter``).
- Pin rule (pre-reg "Harness pin" row): recorded per trial, identical across
  the arms, or the trial is INADMISSIBLE. A missing or mismatched fingerprint
  writes the verdicts as ``inadmissible`` (evidence of the defect is kept,
  append-only ethos) — it does not refuse the write. Structural defects
  (wrong condition, different skills, unequal epoch sets, failed eval) DO
  refuse: they are apparatus errors, not evidence.
- Idempotency: the evidence ``run_id`` is derived deterministically from the
  two Inspect task ids, so re-ingesting the same pair of logs raises
  ``AlreadyIngestedError`` instead of double-counting.
- Treatment = exposure (#384): the treatment is the skill mounted for the arm,
  with its description present in the agent's context. Exposure is measured per
  epoch by a channel-(c) detector (v2): the card's description text, read from
  the pinned ``SKILL.md`` frontmatter, present in the transcript's skill
  listing. ``exposed_skill: bool | None`` joins ``invoked_skill: bool`` on every
  parsed sample (``None`` = not computed — screen lane; never conflated with
  ``False`` = measured not-exposed).
- pi_c is a mandatory recorded stratifier (#384): π̂_c over the Full arm plus
  its Clopper-Pearson interval is computed on every write, returned on
  ``IngestResult.pi_c`` (mandatory) and recorded in the run's ``config_json``.
  Zero invocations with full exposure is ADMISSIBLE — the write proceeds and
  the verdict line carries pi_c = 0/n. At pi_c = 0, the CACE secondary is
  stated as not identified, never computed.
- Paired-write refusal predicates (#384): (a) a Full-arm epoch with exposure
  not detected refuses as ``UnexposedFullEpochError`` (treatment not delivered);
  (b) a Null-arm epoch with exposure or invocation detected refuses as
  ``NullArmContaminationError`` (control-arm contamination, widened from the
  #46 invocation-only check to include channel c).
- Eval logs are zstd-compressed (zip method 93): ingestion goes through
  ``read_eval_log`` only, never raw archive handling.
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import uuid
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field
from scipy.stats import beta as beta_dist  # type: ignore[import-untyped]

from skill_harness.storage.article_fingerprint import ArticleFingerprint
from skill_harness.storage.models import (
    ClauseWrite,
    MetricVersionWrite,
    OracleVerdictWrite,
    RunWrite,
    SampleWrite,
    SkillWrite,
)
from skill_harness.storage.repositories.evidence.clauses import (
    get_clause_by_id,
    insert_clause,
)
from skill_harness.storage.repositories.evidence.metric_identity import (
    append_implementation_restamp,
    classify_implementation_drift,
    record_semantic_digest,
)
from skill_harness.storage.repositories.evidence.metric_versions import (
    get_metric_version,
    insert_metric_version,
)
from skill_harness.storage.repositories.evidence.oracle_verdicts import (
    mint_oracle_verdict,
)
from skill_harness.storage.repositories.evidence.runs import (
    get_run_by_id,
    insert_run,
)
from skill_harness.storage.repositories.evidence.samples import insert_sample
from skill_harness.storage.repositories.evidence.skills import (
    get_skill_by_id,
    insert_skill,
)
from skill_harness.storage.transaction import writer_transaction
from skill_harness.subject.implementation_identity import semantic_digest
from skill_harness.subject.inspect_adapter import SubjectLayerNotInstalledError
from skill_harness.subject.paired_eligibility import (
    EpochFacts,
    PairAssessment,
    UnmeasurableReason,
    assess_pairs,
    rule_from_mapping,
)

# Whole-skill sentinel clause: v0.2's unit of evaluation is the whole skill
# (Full-vs-Null), not an extracted clause. Real clauses index from 0, so -1 is
# reserved and cannot collide (UNIQUE(skill_id, clause_index)).
WHOLE_SKILL_CLAUSE_INDEX: int = -1
OUTCOME_AXIS: str = "outcome"

# Version of the subject outcome-oracle decision logic (score decoding +
# pairing + observation mapping). Bump on any semantic change; the registered
# implementation_hash pins the exact source alongside it.
# 0.3.0: π_c instrumentation (#52) — pairing gains the zero-invocation refusal
# and the Null-contamination structural check; runs record the π_c block.
# 0.4.0: treatment = exposure (#384) — pairing gains the v2 channel-(c)
# exposure detector, the ZeroInvocationError is retired from the write path,
# and the two new refusal predicates (unexposed Full, exposed/invoked Null)
# replace the old invocation-only contamination check.
# 0.4.1: identity moved, logic did not (#391 sized run, 2026-09-03). The 0.4.0
# identity was registered against this module at 4001686. #411 then added the
# runner_config recording that RAT-0001 section 2 requires at ingest, and #413
# added normalised_keys_dropped; 28 lines, none of them in score decoding,
# pairing or observation mapping (git diff 4001686 57a0790 -- this file). Both
# changes are signature and docstring edits, which the #209 ruling treats as
# identity-bearing, so the drift check refused and the restamp path did not
# apply. Ingesting under 4001686 would satisfy the hash and violate section 2.
# This bump declares the new identity for the module that carries the block
# the ratification demands; it is not a repair of 0.4.0, and 0.4.0 evidence
# (the 2026-09-01 pilot pair) is not the same measurement as 0.4.1 evidence.
# 0.5.0: split-oracle outcome variable (#424).  The ingest now carries
# paired_cells_completion and silent_violation blocks when the eval log
# carries invariant_oracle + completion_oracle scores.  The new blocks are
# absent on legacy pass_fail runs (store is append-only, existing evidence
# untouched).  Oracle identity bump: the split-oracle scorers change the
# decision logic — runs scored under 0.4.1 (conjunction) are not the same
# measurement as runs scored under 0.5.0 (invariant + completion).
# 0.5.1 (MRB-351): bind the primary score and metric name to the named
# invariant endpoint and require both registered binary endpoints. The module
# hash pins the full ingest implementation, including ordinary single scorers.
# 0.5.2 (#944): the write path refuses a split-oracle sample without both
# scores, so the Pi lane cannot write what parse_eval_log refuses.
# 0.5.3 (#966): each sample's reported model and stop reason are parsed and
# stored. No score, pairing or refusal changes; the identity moves because the
# module hash pins every byte and a 0.5.2 store would refuse the drift.
# 0.5.4 (#966): a run that registered an eligibility rule compares only the pairs
# the rule admits. A run without a rule is scored exactly as under 0.5.3.
ORACLE_METRIC_VERSION: str = "0.5.4"
_INVARIANT_SCORER = "invariant_oracle"
_COMPLETION_SCORER = "completion_oracle"
_SPLIT_SCORERS = frozenset({_INVARIANT_SCORER, _COMPLETION_SCORER})

# π_c (invocation-rate) instrumentation — #46 resolution binds the contract.
# v1 detector = branch (a) only: a Skill tool-call whose arguments name the
# skill under test. Branch (b) (a visible SKILL.md file-read) is DEAD CODE
# under the inspect_swe.claude_code solver (the Skill tool loads SKILL.md
# internally) and stays excluded until a non-claude_code solver exists.
PI_C_DETECTOR_VERSION: str = "v1-skill-tool-call"
EXPOSURE_DETECTOR_VERSION: str = "v2-description-channel"
SKILL_TOOL_FUNCTION: str = "Skill"
SKILL_TOOL_ARGUMENT: str = "skill"  # arguments key naming the invoked skill
PI_C_CONFIDENCE: float = 0.95

_SCORE_VALUE_MAP: dict[str, float] = {"C": 1.0, "I": 0.0}


class EvalLogIngestError(ValueError):
    """Base error for the .eval → evidence-store write path."""


class EvalLogNotSuccessError(EvalLogIngestError):
    """Raised when an eval log did not complete successfully (apparatus error)."""


class PairedLogMismatchError(EvalLogIngestError):
    """Raised when the two logs are not a valid Full/Null pair (apparatus error)."""


class AlreadyIngestedError(EvalLogIngestError):
    """Raised when this pair of Inspect task ids was already written."""


class MetricImplementationDriftError(EvalLogIngestError):
    """Raised when the store's (metric_id, version) row pins a hash that no
    longer matches the live module (S88 condition K2 — fail-closed re-check)."""


class PiCSummary(BaseModel):
    """π̂_c over the treated (Full) arm, with its Clopper-Pearson interval.

    Mandatory on every :class:`IngestResult` — availability evidence never
    ships without its invocation rate (#52: "mandatory, not optional").
    """

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    invocations: int
    trials: int
    pi_c_hat: float
    ci_low: float
    ci_high: float
    confidence: float


class NoEligiblePairsError(EvalLogIngestError):
    """The registered rule leaves no pair to compare (#966). The attempts stay stored."""


class ZeroInvocationError(EvalLogIngestError):
    """Refusal: the treated (Full) arm shows ZERO detected skill invocations.

    A dead treated arm cannot distinguish "no effect" from "never invoked", so
    no effect verdict is producible — the run surfaces as an INSTRUMENTATION
    FINDING (delivery failure) instead of a null effect (#52). Carries the
    mandatory π̂_c block on ``pi_c`` so the finding renders with its interval.

    .. deprecated::
        As of #387, ZeroInvocationError is retired from the write path. Zero
        invocations with full exposure is admissible (pi_c = 0/n). This class
        is kept for backward compatibility with callers that catch it.
    """

    def __init__(self, message: str, *, pi_c: PiCSummary) -> None:
        super().__init__(message)
        self.pi_c = pi_c


class UnexposedFullEpochError(EvalLogIngestError):
    """Refusal: a Full-arm epoch has exposure not detected (#384).

    The treatment was not delivered in this epoch — the skill's description
    was not present in the transcript. This is an apparatus error, not
    evidence. Carries the epoch index for locating the failure.
    """

    def __init__(self, message: str, *, epoch: int) -> None:
        super().__init__(message)
        self.epoch = epoch


class NullArmContaminationError(EvalLogIngestError):
    """Refusal: a Null-arm epoch has exposure or invocation detected (#384).

    Widened from the #46 invocation-only contamination check to include
    channel-(c) exposure. The Skill tool is structurally not launchable
    in the Null arm and the skill's description is not mounted, so either
    detection means mislabelled arms or a misconfigured harness — an
    apparatus error, not evidence.
    """

    def __init__(self, message: str, *, epoch: int, channel: str) -> None:
        super().__init__(message)
        self.epoch = epoch
        self.channel = channel


class ParsedSample(BaseModel):
    """One subject trial extracted from an Inspect eval log."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    condition: Literal["full", "null"]
    skill_name: str
    epoch: int
    scorer_name: str
    # Non-finite refused at the MODEL layer, not only in the parse helper (#363).
    # `_observation(nan, x)` returns 0.5 because both ordered comparisons are
    # False, so a NaN would be recorded as a genuine tie and would dilute every
    # Gate-2 table built from the pair. PR #364's M4 survivor measured that a
    # guard in `_score_to_float` alone does not close this: callers that build
    # `ParsedSample` directly never reach the helper.
    score_value: Annotated[float, Field(allow_inf_nan=False)]  # 1.0 pass | 0.0 fail
    invoked_skill: bool  # v1 π_c detector verdict for this trial (#46/#52)
    # v2 exposure detector (#384). True/False = measured; None = not computed
    # (screen lane has no skill directory). Never store "not computed" as False.
    exposed_skill: bool | None = None
    output_text: str
    subject_model: str
    harness_pin_json: str | None
    harness_pin_fingerprint: str | None
    normalised_keys_dropped: tuple[str, ...] = ()
    input_tokens: int | None
    cache_read_input_tokens: int | None
    cache_creation_input_tokens: int | None
    output_tokens: int | None
    usd: float | None
    #: #424: split-oracle scores for trap-discipline. When outcome_type is
    #: ``invariant``, the eval log carries two scorers: ``invariant_oracle``
    #: (I) and ``completion_oracle`` (C). These fields are absent on legacy
    #: ``pass_fail`` runs.  ``score_value`` continues to hold the primary (I)
    #: score when present; for ``pass_fail`` runs it holds the conjunction.
    score_value_invariant: Annotated[float, Field(allow_inf_nan=False)] | None = None
    score_value_completion: Annotated[float, Field(allow_inf_nan=False)] | None = None
    #: #966: the model identifier and stop reason the log's final output reported
    #: for this sample, unchanged. None when the log carried none. They are the
    #: provider's report as the log relays it, not proof of which model answered.
    served_model: str | None = None
    stop_reason: str | None = None
    #: #966: the model each response of the epoch reported, None for a response
    #: that reported none; and the boundary the runtime recorded for the epoch
    #: (``agent_finished`` or ``limit:<kind>``), None when it recorded none.
    served_models: tuple[str | None, ...] = ()
    termination: str | None = None


class UnmeasurableEpoch(BaseModel):
    """A launched epoch with no usable measurement (#966). It is never a failed task."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    facts: EpochFacts
    # Read from whatever transcript survived. None = not computed.
    invoked_skill: bool | None = None
    exposed_skill: bool | None = None


class ParsedEvalLog(BaseModel):
    """The write-relevant projection of one Inspect ``.eval`` log."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    task_name: str
    task_id: str
    created: str
    status: str
    samples: tuple[ParsedSample, ...]
    #: #966: launched epochs that could not be measured. Only a run that registered
    #: an eligibility rule may carry any; every other write refuses them.
    unmeasurable: tuple[UnmeasurableEpoch, ...] = ()


class IngestResult(BaseModel):
    """What one paired ingest wrote, including write-time evidence admissibility."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    run_id: str
    skill_id: str
    clause_id: str
    sample_ids: tuple[str, ...]
    verdict_ids: tuple[str, ...]
    admissibility_state: Literal["admissible", "inadmissible"]
    inadmissibility_reason: str | None
    pi_c: PiCSummary  # mandatory — never optional (#52)
    exposure: ExposureSummary  # mandatory — never optional (#384)


def detect_skill_invocation(messages: Iterable[object], skill_name: str) -> bool:
    """v1 π_c detector (#46 branch (a)): did this trial invoke the skill?

    Fires iff the message stream contains a tool-call entry with
    ``function == "Skill"`` and ``arguments["skill"] == skill_name``. Only
    ``tool_calls`` lists are consulted — tool-role RESULT messages also carry a
    ``function`` field and must not count. Branch (b) (a visible file-read of
    the skill's SKILL.md) is dead code under the ``inspect_swe.claude_code``
    solver and stays excluded (#46).

    Deliberately conservative: any shape this duck-typed scan does not
    recognize counts as NOT invoked (an undercount can only make the
    zero-invocation refusal fire more, never fabricate an invocation).
    """
    if not skill_name:
        return False
    for message in messages:
        calls = getattr(message, "tool_calls", None) or ()
        for call in calls:
            if getattr(call, "function", None) != SKILL_TOOL_FUNCTION:
                continue
            arguments = getattr(call, "arguments", None)
            if isinstance(arguments, dict) and arguments.get(SKILL_TOOL_ARGUMENT) == skill_name:
                return True
    return False


class ExposureSummary(BaseModel):
    """Exposure summary for a set of parsed samples.

    Records whether the skill's description was present in each epoch's
    transcript (channel c, detector v2). Mandatory alongside pi_c on
    every IngestResult (#384).
    """

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    exposed_count: int
    trials: int
    detector_version: str


def detect_skill_exposure(messages: Iterable[object], skill_description: str) -> bool:
    """v2 exposure detector (#384 channel c): was the skill's description
    present in the transcript's skill listing?

    Fires iff the message stream contains a message whose content includes
    the skill's description text as a substring. Under the
    ``inspect_swe.claude_code`` solver, the first user message carries
    Claude Code's skill listing and the card's frontmatter description
    appears in it verbatim. Role is not required: an undercount can only
    make the unexposed-Full refusal fire more, never fabricate an exposure.

    Deliberately conservative: any shape this duck-typed scan does not
    recognize counts as NOT exposed.
    """
    if not skill_description:
        return False
    for message in messages:
        content = getattr(message, "content", None)
        if isinstance(content, str) and skill_description in content:
            return True
        # Some message objects store content as a list of dicts / objects
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and skill_description in part.get("text", ""):
                    return True
                text = getattr(part, "text", None)
                if isinstance(text, str) and skill_description in text:
                    return True
    return False


_YAML_BLOCK_SCALAR_INDICATORS = frozenset({">", ">-", ">+", "|", "|-", "|+"})


def _extract_skill_description(skill_dir: Path) -> str:
    """Extract the description from a SKILL.md frontmatter block.

    Supports single-line scalars (plain or quoted) and YAML block scalars
    (``>`` / ``|`` and their chomp variants). Folded style (``>``) joins
    continuation lines with a single space — the shape Claude Code's skill
    listing carries. Returns an empty string if the file is missing, has no
    frontmatter, has no description key, or carries a bare block indicator
    with no body (never returns the indicator character as the description).
    """
    skill_file = skill_dir / "SKILL.md"
    if not skill_file.is_file():
        return ""
    text = skill_file.read_text(encoding="utf-8")
    if not text.startswith("---"):
        return ""
    parts = text.split("---", 2)
    if len(parts) < 3:
        return ""
    lines = parts[1].splitlines()
    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        if not stripped.startswith("description:"):
            i += 1
            continue
        value = stripped[len("description:") :].strip()
        if value in _YAML_BLOCK_SCALAR_INDICATORS:
            folded = value.startswith(">")
            collected: list[str] = []
            i += 1
            while i < len(lines):
                cont = lines[i]
                if cont.startswith((" ", "\t")):
                    collected.append(cont.strip())
                    i += 1
                    continue
                if not cont.strip():
                    collected.append("")
                    i += 1
                    continue
                break
            body_parts = [p for p in collected if p]
            if not body_parts:
                return ""
            return " ".join(body_parts) if folded else "\n".join(body_parts)
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        return value
    return ""


def clopper_pearson(
    invocations: int, trials: int, *, confidence: float = PI_C_CONFIDENCE
) -> tuple[float, float]:
    """Exact (Clopper-Pearson) two-sided binomial interval for π_c.

    Beta-quantile form: lower = Beta(a/2; x, n-x+1), upper = Beta(1-a/2; x+1,
    n-x) at level a = 1-confidence, with the exact closed endpoints 0 at x=0
    and 1 at x=n. Chosen over
    approximate intervals because π_c reporting is mandatory at any n and the
    treated-arm n here is routinely tiny (#52).
    """
    if trials < 1:
        raise ValueError(f"trials must be >= 1; got {trials}")
    if not 0 <= invocations <= trials:
        raise ValueError(f"invocations must be in [0, {trials}]; got {invocations}")
    if not 0.0 < confidence < 1.0:
        raise ValueError(f"confidence must be in (0, 1); got {confidence}")
    alpha = 1.0 - confidence
    low = (
        0.0
        if invocations == 0
        else float(beta_dist.ppf(alpha / 2, invocations, trials - invocations + 1))
    )
    high = (
        1.0
        if invocations == trials
        else float(beta_dist.ppf(1 - alpha / 2, invocations + 1, trials - invocations))
    )
    return low, high


def _output_facts(output: object) -> tuple[str | None, str | None]:
    """Return ``(served_model, stop_reason)`` as a sample's output reported them.

    Values pass through unchanged; an absent or empty one is None. Inspect writes
    "unknown" for a stop reason it could not classify, and that word is kept.
    """
    model = getattr(output, "model", None)
    try:
        stop_reason = getattr(output, "stop_reason", None)
    except IndexError:
        # Inspect's ModelOutput.stop_reason reads choices[0]; an output with no
        # choices reported no stop reason.
        stop_reason = None
    return (str(model) if model else None, str(stop_reason) if stop_reason else None)


def _served_models(sample: object) -> tuple[str | None, ...]:
    """The model each response of a sample reported, None where one reported none.

    Every completed subject call is read, not only the last, so a call another
    model served mid-epoch is visible. Calls made under a model role (a grader,
    for example) and calls that failed are not subject responses.
    """
    calls = [
        event
        for event in getattr(sample, "events", None) or ()
        if getattr(event, "event", None) == "model"
        and not getattr(event, "role", None)
        and not getattr(event, "error", None)
        and not getattr(event, "pending", None)
    ]
    served: list[str | None] = []
    for output in [call.output for call in calls] or [getattr(sample, "output", None)]:
        served.append(_output_facts(output)[0])
        fallback = getattr(output, "fallback", None)
        if fallback is not None:
            served.append(str(fallback.fallback_model))
    return tuple(served)


def _termination(sample: object) -> str | None:
    """The boundary Inspect recorded for a sample, or None when it recorded none.

    Read from the sample's own lifecycle fields, never from the stop reason. An
    operator's stop, or a limit a custom scorer or tool raised, is not a boundary
    of the task.
    """
    if getattr(sample, "error", None) or not getattr(sample, "completed_at", None):
        return None
    limit = getattr(sample, "limit", None)
    if limit is None:
        return "agent_finished"
    kind = str(limit.type)
    return None if kind in {"operator", "custom"} else f"limit:{kind}"


def _unmeasurable_epoch(
    sample: Any,
    *,
    condition: Literal["full", "null"],
    skill_name: str,
    skill_description: str,
    failure: UnmeasurableReason,
    detail: str,
) -> UnmeasurableEpoch:
    usage = _sum_usage(getattr(sample, "model_usage", None) or {})
    messages = sample.messages or []
    return UnmeasurableEpoch(
        facts=EpochFacts(
            condition=condition,
            epoch=int(sample.epoch),
            failure=failure,
            detail=detail[:500],
            termination=_termination(sample),
            stop_reason=_output_facts(sample.output)[1],
            served_models=_served_models(sample),
            input_tokens=usage.input_tokens,
            cache_read_input_tokens=usage.cache_read,
            cache_creation_input_tokens=usage.cache_write,
            output_tokens=usage.output_tokens,
            usd=usage.usd,
        ),
        invoked_skill=detect_skill_invocation(messages, skill_name),
        exposed_skill=(
            detect_skill_exposure(messages, skill_description) if skill_description else None
        ),
    )


def parse_eval_log(
    path: Path, *, skill_description: str = "", keep_unmeasurable: bool = False
) -> ParsedEvalLog:
    """Parse one Inspect ``.eval`` log into the write-relevant projection.

    Requires the optional ``[inspect]`` extra (lazy import, same convention as
    ``build_paired_tasks``).

    :param skill_description: the pinned SKILL.md frontmatter description text.
        When non-empty, each sample's ``exposed_skill`` is computed by the v2
        channel-(c) detector. When empty (screen lane), ``exposed_skill`` is
        ``None`` (typed "not computed" — never ``False``).
    :param keep_unmeasurable: return a sample that errored, or whose score is
        missing or malformed, as an :class:`UnmeasurableEpoch` with its cost,
        instead of raising. Only a run that registered an eligibility rule asks
        for this (#966).
    :raises SubjectLayerNotInstalledError: optional extra not installed.
    :raises EvalLogIngestError: a sample has missing or malformed scores.
    """
    try:
        from inspect_ai.log import read_eval_log
    except ImportError as exc:  # pragma: no cover — exercised only sans extra
        raise SubjectLayerNotInstalledError(
            'parsing .eval logs requires the optional extra: pip install "skill-harness[inspect]"'
        ) from exc

    log = read_eval_log(str(path))
    samples: list[ParsedSample] = []
    unmeasurable: list[UnmeasurableEpoch] = []
    for s in log.samples or []:
        try:
            if keep_unmeasurable and s.error:
                raise _SampleErrored(s.error.message)
            samples.append(_parse_sample(log, s, path, skill_description))
        except EvalLogIngestError as exc:
            if not keep_unmeasurable:
                raise
            metadata = s.metadata or {}
            unmeasurable.append(
                _unmeasurable_epoch(
                    s,
                    # A sample whose arm is unknown cannot be excluded from an arm.
                    condition=_require_condition(metadata.get("condition"), path),
                    skill_name=str(metadata.get("skill", "")),
                    skill_description=skill_description,
                    failure=(
                        UnmeasurableReason.HARNESS_FAILURE
                        if isinstance(exc, _SampleErrored)
                        else UnmeasurableReason.ORACLE_FAILED
                    ),
                    detail=str(exc),
                )
            )
    return ParsedEvalLog(
        task_name=log.eval.task,
        task_id=log.eval.task_id,
        created=log.eval.created,
        status=str(log.status),
        samples=tuple(samples),
        unmeasurable=tuple(unmeasurable),
    )


class _SampleErrored(EvalLogIngestError):
    """Inspect recorded an error for the sample, so its score is not an outcome."""


def _parse_sample(log: Any, s: Any, path: Path, skill_description: str) -> ParsedSample:
    if not s.scores:
        raise EvalLogIngestError(f"{path}: sample id={s.id} epoch={s.epoch} has no scores")
    sample = f"sample id={s.id} epoch={s.epoch}"
    inv_score_val: float | None = None
    comp_score_val: float | None = None
    if _SPLIT_SCORERS.intersection(s.scores):
        if s.scores.keys() != _SPLIT_SCORERS:
            raise EvalLogIngestError(
                f"{path}: {sample}: the registered split oracle requires exactly "
                f"{sorted(_SPLIT_SCORERS)}. Found {sorted(s.scores)}."
            )
        scorer_name = _INVARIANT_SCORER
        inv_score_val = _split_score(s.scores[_INVARIANT_SCORER].value, path, sample, scorer_name)
        comp_score_val = _split_score(
            s.scores[_COMPLETION_SCORER].value, path, sample, _COMPLETION_SCORER
        )
        score_val = inv_score_val
    else:
        scorer_name, score = next(iter(s.scores.items()))
        score_val = _score_to_float(score.value, path, sample=sample)
    metadata = s.metadata or {}
    pin = metadata.get("harness_pin")
    usage = _sum_usage(getattr(s, "model_usage", None) or {})
    completion = getattr(s.output, "completion", "") or ""
    served_model, stop_reason = _output_facts(s.output)
    skill_name = str(metadata.get("skill", ""))
    return ParsedSample(
        condition=_require_condition(metadata.get("condition"), path),
        skill_name=skill_name,
        invoked_skill=detect_skill_invocation(s.messages or [], skill_name),
        exposed_skill=(
            detect_skill_exposure(s.messages or [], skill_description)
            if skill_description
            else None
        ),
        epoch=int(s.epoch),
        scorer_name=scorer_name,
        score_value=score_val,
        score_value_invariant=inv_score_val,
        score_value_completion=comp_score_val,
        output_text=completion,
        subject_model=str((pin or {}).get("model") or log.eval.model),
        harness_pin_json=(
            json.dumps(pin, sort_keys=True, separators=(",", ":")) if pin is not None else None
        ),
        harness_pin_fingerprint=metadata.get("harness_pin_fingerprint"),
        normalised_keys_dropped=tuple(metadata.get("normalised_keys_dropped", ())),
        input_tokens=usage.input_tokens,
        cache_read_input_tokens=usage.cache_read,
        cache_creation_input_tokens=usage.cache_write,
        output_tokens=usage.output_tokens,
        usd=usage.usd,
        served_model=served_model,
        stop_reason=stop_reason,
        served_models=_served_models(s),
        termination=_termination(s),
    )


def paired_epoch_facts(full: ParsedEvalLog, null: ParsedEvalLog) -> list[EpochFacts]:
    """What both logs observed about every epoch they carry, for the registered rule."""
    return [
        EpochFacts(
            condition=s.condition,
            epoch=s.epoch,
            score=s.score_value,
            termination=s.termination,
            stop_reason=s.stop_reason,
            served_models=s.served_models,
            input_tokens=s.input_tokens,
            cache_read_input_tokens=s.cache_read_input_tokens,
            cache_creation_input_tokens=s.cache_creation_input_tokens,
            output_tokens=s.output_tokens,
            usd=s.usd,
        )
        for log in (full, null)
        for s in log.samples
    ] + [u.facts for log in (full, null) for u in log.unmeasurable]


def ingest_paired_eval_logs(
    *,
    full_log: Path,
    null_log: Path,
    skill_dir: Path,
    conn: sqlite3.Connection,
    runner_config: Mapping[str, Any] | None = None,
) -> IngestResult:
    """Parse a Full/Null ``.eval`` pair and write it to the evidence store.

    Convenience composition of :func:`parse_eval_log` (needs the ``[inspect]``
    extra) and :func:`write_paired_evidence` (pure).

    :param runner_config: Optional runner-declared config, recorded verbatim
        under ``config_json["runner"]``. See :func:`write_paired_evidence`.

    When ``runner_config`` registers an ``eligibility`` rule, every epoch of both
    logs is settled in the attempt record first, in its own transaction, so its
    ending and cost are stored even if the evidence write below then refuses
    (#966). Ingesting the same logs again completes the write.
    """
    skill_description = _extract_skill_description(skill_dir)
    registered = bool(runner_config and "eligibility" in runner_config)
    full, null = (
        parse_eval_log(log, skill_description=skill_description, keep_unmeasurable=registered)
        for log in (full_log, null_log)
    )
    if registered:
        from skill_harness.subject.paired_attempts import settle_inspect_study

        assert runner_config is not None
        full, null = settle_inspect_study(conn, full=full, null=null, runner_config=runner_config)
    return write_paired_evidence(
        full=full,
        null=null,
        skill_dir=skill_dir,
        conn=conn,
        runner_config=runner_config,
    )


def write_paired_evidence(
    *,
    full: ParsedEvalLog,
    null: ParsedEvalLog,
    skill_dir: Path,
    conn: sqlite3.Connection,
    runner_config: Mapping[str, Any] | None = None,
) -> IngestResult:
    """Write one parsed Full/Null pair through the evidence-admissibility machinery.

    Writes (single ``BEGIN IMMEDIATE`` transaction): the skill row (idempotent,
    ``skill_id`` = SHA-256 of SKILL.md bytes, extractor convention), the
    whole-skill sentinel clause, the outcome-oracle ``metric_versions`` row,
    one ``runs`` row (``run_kind='evaluate_skill'``), one sample per (arm,
    epoch) carrying the harness-pin fields, and one ``full_vs_null`` Tier-1
    verdict per epoch with observation 1.0 (Full passed, Null failed) / 0.5
    (tie) / 0.0 (Null passed, Full failed).

    Harness-pin rule applied at write time: every sample must carry a pin
    fingerprint and all fingerprints must be identical across both arms, else
    every verdict of this run is written ``inadmissible``
    (``harness_pin_missing`` / ``harness_pin_mismatch``).

    π_c rule (#52): π̂_c over the Full arm plus its Clopper-Pearson interval is
    computed on every write, returned on ``IngestResult.pi_c`` (mandatory) and
    recorded in the run's ``config_json``.

    Exposure rule (#384): exposure is measured per epoch by the v2 channel-(c)
    detector. Zero invocations with full exposure is ADMISSIBLE — the write
    proceeds, records pi_c = 0/n with its interval, and the verdict line carries
    it. The CACE secondary is stated as not identified at pi_c = 0.

    Runner config (#409): a sized run under a ratification records what it
    declared -- the RAT id and record path, the declared skill_id, task_family
    and estimand, and the route and model string -- under
    ``config_json["runner"]``, verbatim and unvalidated here. Two reasons it is
    recorded rather than derived. Section 2 of a Gate-2 ratification requires
    the reference to travel in the runner's config and be recorded at ingest.
    And the route is no longer recoverable from the recorded model identifier:
    ``anthropic/claude-sonnet-5`` names the direct API to Inspect and the
    OpenRouter route to this repository's own CLI, so the route survives only
    because the runner writes it down. An ingest without the block keeps
    working and simply carries no ``runner`` key.

    Eligibility (#966): when ``runner_config["eligibility"]`` holds a registered
    rule, only pairs whose two epochs are both eligible are compared. Every parsed
    epoch still gets its sample row, marked ``admitted`` or ``refused``, and the
    per-arm counts and excluded pairs are recorded under
    ``config_json["eligibility"]``. Without a rule nothing is excluded and
    ``admission`` stays NULL, which is how every earlier run was written.

    :raises NoEligiblePairsError: the registered rule leaves no pair to compare.
    :raises EligibilityRuleError: ``runner_config["eligibility"]`` is not a valid rule.
    :raises EvalLogNotSuccessError: either log's status is not ``success``.
    :raises PairedLogMismatchError: the logs are not a valid Full/Null pair.
    :raises UnexposedFullEpochError: a Full-arm epoch has exposure not detected.
    :raises NullArmContaminationError: a Null-arm epoch has exposure or
        invocation detected (#384, widened from #46).
    :raises AlreadyIngestedError: this pair of task ids was already written.
    :raises FileNotFoundError: ``skill_dir`` has no SKILL.md.
    """
    _validate_pair(full, null)
    assessment = _assess_eligibility(full, null, runner_config)
    # Every guard above and the harness pin below read all parsed epochs. The
    # estimate and its stratifiers read `full_used` and `null_used`.
    full_used, null_used = full, null
    if assessment is not None:
        eligible = assessment.eligible_epochs
        full_used, null_used = (
            log.model_copy(update={"samples": tuple(s for s in log.samples if s.epoch in eligible)})
            for log in (full, null)
        )

    pi_c = _pi_c_summary(full_used.samples)
    exposure = _exposure_summary(full_used.samples)

    skill_source = skill_dir / "SKILL.md"
    if not skill_source.is_file():
        raise FileNotFoundError(f"no SKILL.md in skill_dir: {skill_dir}")
    source_bytes = skill_source.read_bytes()
    skill_id = hashlib.sha256(source_bytes).hexdigest()
    skill_name = full.samples[0].skill_name

    run_id = _derived_run_id(full.task_id, null.task_id)
    if get_run_by_id(conn, run_id) is not None:
        raise AlreadyIngestedError(
            f"task pair ({full.task_id}, {null.task_id}) already ingested as run {run_id}"
        )

    admissibility_state, inadmissibility_reason = _pin_admissibility(full, null)
    scorer_name = full.samples[0].scorer_name
    metric_id = f"subject:{scorer_name}"
    clause_id = hashlib.sha256(f"{skill_id}:{WHOLE_SKILL_CLAUSE_INDEX}".encode()).hexdigest()
    now = _utcnow_iso()

    sample_ids: list[str] = []
    verdict_ids: list[str] = []
    with writer_transaction(conn):
        if get_skill_by_id(conn, skill_id) is None:
            insert_skill(
                conn,
                SkillWrite(
                    skill_id=skill_id,
                    name=skill_name,
                    source_path=str(skill_source),
                    source_sha256=skill_id,
                    imported_at=now,
                ),
            )
        if get_clause_by_id(conn, clause_id) is None:
            insert_clause(
                conn,
                ClauseWrite(
                    clause_id=clause_id,
                    skill_id=skill_id,
                    clause_index=WHOLE_SKILL_CLAUSE_INDEX,
                    rendering_index=WHOLE_SKILL_CLAUSE_INDEX,
                    clause_text=(
                        "WHOLE-SKILL — v0.2 Full-vs-Null primary contrast "
                        "(subject-layer outcome oracle; not an extracted clause)"
                    ),
                    axis=OUTCOME_AXIS,
                    comparator="increase",
                    oracle_tier=1,
                    vacuity_flag="none",
                    falsifying_case_schema_sha256=None,
                    created_at=now,
                ),
            )
        existing_metric = get_metric_version(conn, metric_id, ORACLE_METRIC_VERSION)
        if existing_metric is not None:
            # S88 K2 fail-closed re-check: the existence guard alone would let a
            # drifted module keep minting verdicts under a stale registered hash
            # (tamper-evidence blind spot — the hash is otherwise computed at
            # exactly one time, first insert). Raising here aborts the
            # transaction; nothing is written.
            live_hash = _oracle_implementation_hash()
            live_semantic = _oracle_semantic_digest()
            # #209: ask the SECOND question before refusing. A raw-byte mismatch
            # used to end in an unconditional raise, so editing a comment in this
            # module locked the identity permanently and the append-only row could
            # not be corrected. Now a drift whose AST identity digest is unchanged
            # is cleared by APPENDING a compensating restamp. Safeguard A is not
            # weakened: a behaviour change still refuses, and so does an identity
            # holding no digest to compare against.
            #
            # The comparison is delegated ENTIRELY to classify_implementation_drift
            # rather than pre-checked against the row's own hash. That row is
            # append-only and keeps its original hash forever, so after one restamp
            # the recorded hash and the live hash differ permanently while the
            # identity is settled -- pre-checking the recorded hash made every
            # later ingest refuse.
            verdict = classify_implementation_drift(
                conn,
                metric_id=metric_id,
                version=ORACLE_METRIC_VERSION,
                recorded_hash=existing_metric["implementation_hash"],
                live_hash=live_hash,
                live_semantic=live_semantic,
            )
            if verdict.is_current:
                # The hash in force matches, so the module on disk provably IS the
                # registered one and its identity digest is trustworthy. Recording
                # it here is the backfill that heals identities registered before
                # this repair existed: the first ingest after upgrading, BEFORE any
                # edit, gives the identity a digest, so a later comment edit is
                # repairable rather than terminal.
                record_semantic_digest(
                    conn,
                    metric_id=metric_id,
                    version=ORACLE_METRIC_VERSION,
                    implementation_hash=live_hash,
                    semantic=live_semantic,
                )
            elif verdict.restampable:
                append_implementation_restamp(conn, verdict)
            else:
                raise MetricImplementationDriftError(
                    f"metric_versions row ({metric_id!r}, {ORACLE_METRIC_VERSION!r}) pins "
                    f"implementation_hash {existing_metric['implementation_hash']}, but the "
                    f"live oracle module hashes to {live_hash} -- {verdict.reason}"
                )
        else:
            insert_metric_version(
                conn,
                MetricVersionWrite(
                    metric_id=metric_id,
                    version=ORACLE_METRIC_VERSION,
                    implementation_hash=_oracle_implementation_hash(),
                    tier=1,
                    audited=0,
                    # Mechanical validity = the offline unit tests over score
                    # decoding + pairing + observation mapping
                    # (tests/test_subject_ingest.py); sandbox execution is
                    # environment, pinned by the harness pin.
                    mechanical_validity_test_passed=1,
                    registered_at=now,
                ),
            )
            # Record the identity digest in the SAME transaction as the row it
            # describes, so the two can never disagree. A newly registered
            # identity is therefore repairable from its first ingest onward; the
            # backfill above exists for identities registered before this code.
            record_semantic_digest(
                conn,
                metric_id=metric_id,
                version=ORACLE_METRIC_VERSION,
                implementation_hash=_oracle_implementation_hash(),
                semantic=_oracle_semantic_digest(),
            )
        insert_run(
            conn,
            RunWrite(
                run_id=run_id,
                skill_id=skill_id,
                run_kind="evaluate_skill",
                config_json=json.dumps(
                    {
                        "source": "inspect_eval_log",
                        "contrast": "full_vs_null",
                        "full_task_id": full.task_id,
                        "full_task_name": full.task_name,
                        "null_task_id": null.task_id,
                        "null_task_name": null.task_name,
                        "scorer": scorer_name,
                        "harness_pin_json": full.samples[0].harness_pin_json,
                        "harness_pin_fingerprint": full.samples[0].harness_pin_fingerprint,
                        "pi_c": {"detector": PI_C_DETECTOR_VERSION, **pi_c.model_dump()},
                        # SERS delivery (#388) reads value/passes/epochs from this
                        # block verbatim — never exposed_count/trials. detector is
                        # extra context for store readers; build_delivery ignores it.
                        "exposure": {
                            "value": (
                                exposure.exposed_count / exposure.trials if exposure.trials else 0.0
                            ),
                            "passes": exposure.exposed_count,
                            "epochs": exposure.trials,
                            "detector": EXPOSURE_DETECTOR_VERSION,
                        },
                        "paired_cells": _paired_cell_counts(full_used, null_used),
                        # #424: when the split oracle is used (outcome_type
                        # invariant), the ingest also records paired_cells on
                        # the completion lattice and silent-violation counts
                        # per arm.  The presence of these blocks signals the
                        # decision layer to use the split-oracle path.
                        **(_split_oracle_config(full_used, null_used)),
                        # #966: absent when the run registered no rule.
                        **({"eligibility": assessment.block()} if assessment else {}),
                        "normalised_keys_dropped": list(full.samples[0].normalised_keys_dropped),
                        # Omitted entirely when absent rather than written as
                        # null: a present-but-null key reads as "this run
                        # declared nothing", which is a claim, while an absent
                        # key is the honest "this ingest predates the block".
                        **({"runner": dict(runner_config)} if runner_config else {}),
                    },
                    sort_keys=True,
                ),
                started_at=full.created,
                # the pair is already finished when ingested — no in-flight state
                completed_at=now,
            ),
        )

        by_epoch: dict[int, dict[str, str]] = {}
        for log in (full, null):
            for parsed in log.samples:
                sample_id = str(uuid.uuid4())
                insert_sample(
                    conn,
                    SampleWrite(
                        sample_id=sample_id,
                        run_id=run_id,
                        clause_id=clause_id,
                        condition=parsed.condition,
                        subject_model=parsed.subject_model,
                        subject_seed=None,
                        output_text=parsed.output_text,
                        output_sha256=hashlib.sha256(
                            parsed.output_text.encode("utf-8")
                        ).hexdigest(),
                        sampled_at=log.created,
                        sample_index=parsed.epoch,
                        input_tokens=parsed.input_tokens,
                        cache_read_input_tokens=parsed.cache_read_input_tokens,
                        cache_creation_input_tokens=parsed.cache_creation_input_tokens,
                        output_tokens=parsed.output_tokens,
                        usd=parsed.usd,
                        harness_pin_json=parsed.harness_pin_json,
                        harness_pin_fingerprint=parsed.harness_pin_fingerprint,
                        # #966: `admission` is NULL when the run registered no
                        # eligibility rule. Under a rule an epoch is refused when
                        # its pair is, because only whole pairs reach a verdict.
                        requested_model=parsed.subject_model,
                        served_model=parsed.served_model,
                        stop_reason=parsed.stop_reason,
                        admission=(
                            None
                            if assessment is None
                            else "admitted"
                            if parsed.epoch in assessment.eligible_epochs
                            else "refused"
                        ),
                    ),
                )
                sample_ids.append(sample_id)
                by_epoch.setdefault(parsed.epoch, {})[parsed.condition] = sample_id

        full_by_epoch = {s.epoch: s for s in full_used.samples}
        null_by_epoch = {s.epoch: s for s in null_used.samples}
        for epoch in sorted(full_by_epoch):
            verdict_id = str(uuid.uuid4())
            # #75/#81: every new mint goes through the guarded entrypoint.
            pin = _article_fingerprint_for_pair(full_by_epoch[epoch], null_by_epoch[epoch])
            mint_oracle_verdict(
                conn,
                OracleVerdictWrite(
                    verdict_id=verdict_id,
                    run_id=run_id,
                    clause_id=clause_id,
                    axis=OUTCOME_AXIS,
                    comparison="full_vs_null",
                    sample_a_id=by_epoch[epoch]["full"],
                    sample_b_id=by_epoch[epoch]["null"],
                    observation=_observation(
                        full_by_epoch[epoch].score_value, null_by_epoch[epoch].score_value
                    ),
                    oracle_tier=1,
                    metric_id=metric_id,
                    metric_version=ORACLE_METRIC_VERSION,
                    judge_id=None,
                    calibration_event_id=None,
                    position_swap_agreement=None,
                    admissibility_state=admissibility_state,
                    inadmissibility_reason=inadmissibility_reason,
                    written_at=now,
                ),
                pin=pin,
            )
            verdict_ids.append(verdict_id)

    return IngestResult(
        run_id=run_id,
        skill_id=skill_id,
        clause_id=clause_id,
        sample_ids=tuple(sample_ids),
        verdict_ids=tuple(verdict_ids),
        admissibility_state=admissibility_state,
        inadmissibility_reason=inadmissibility_reason,
        pi_c=pi_c,
        exposure=exposure,
    )


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _assess_eligibility(
    full: ParsedEvalLog, null: ParsedEvalLog, runner_config: Mapping[str, Any] | None
) -> PairAssessment | None:
    """Apply the rule the run registered, or None when it registered none."""
    if runner_config is None or "eligibility" not in runner_config:
        dropped = sorted(u.facts.epoch for log in (full, null) for u in log.unmeasurable)
        if dropped:
            raise PairedLogMismatchError(
                f"epoch(s) {dropped} could not be measured and the run registered no "
                f"eligibility rule, so nothing says how to treat them (#966)"
            )
        return None
    assessment = assess_pairs(
        paired_epoch_facts(full, null), rule_from_mapping(runner_config["eligibility"])
    )
    if not assessment.eligible_epochs:
        reasons = "; ".join(
            f"epoch {pair['epoch']}: full {pair['full'] or 'eligible'}, "
            f"null {pair['null'] or 'eligible'}"
            for pair in assessment.block()["excluded_pairs"]
        )
        raise NoEligiblePairsError(f"the registered rule leaves no pair to compare: {reasons}")
    return assessment


def _validate_pair(full: ParsedEvalLog, null: ParsedEvalLog) -> None:
    for role, log in (("full", full), ("null", null)):
        if log.status != "success":
            raise EvalLogNotSuccessError(
                f"{role} log {log.task_name!r} has status {log.status!r}, not success"
            )
        if not log.samples and not log.unmeasurable:
            raise PairedLogMismatchError(f"{role} log {log.task_name!r} has no samples")
        wrong = [s.condition for s in log.samples if s.condition != role]
        if wrong:
            raise PairedLogMismatchError(
                f"{role} log {log.task_name!r} carries samples with condition(s) {wrong}"
            )
        epochs = [s.epoch for s in log.samples] + [u.facts.epoch for u in log.unmeasurable]
        if len(epochs) != len(set(epochs)):
            raise PairedLogMismatchError(f"{role} log {log.task_name!r} has duplicate epochs")

    skills = {s.skill_name for s in full.samples} | {s.skill_name for s in null.samples}
    if len(skills) > 1:
        raise PairedLogMismatchError(f"logs disagree on the skill under test: {sorted(skills)}")

    full_epochs, null_epochs = (
        {s.epoch for s in log.samples} | {u.facts.epoch for u in log.unmeasurable}
        for log in (full, null)
    )
    if full_epochs != null_epochs:
        raise PairedLogMismatchError(
            f"unpaired epochs: full={sorted(full_epochs)} null={sorted(null_epochs)}"
        )

    scorers = {s.scorer_name for s in full.samples} | {s.scorer_name for s in null.samples}
    if len(scorers) > 1:
        raise PairedLogMismatchError(f"logs disagree on the scorer: {sorted(scorers)}")
    # #944: the Pi lane builds samples without parse_eval_log, so the #936 rule
    # must also hold here, where both lanes write.
    if scorers and scorers <= _SPLIT_SCORERS:
        incomplete = sorted(
            (s.condition, s.epoch)
            for s in (*full.samples, *null.samples)
            if None in (s.score_value_invariant, s.score_value_completion)
        )
        if incomplete:
            raise PairedLogMismatchError(
                f"the registered split oracle requires both {sorted(_SPLIT_SCORERS)} "
                f"scores on every epoch; (arm, epoch) {incomplete} lack one"
            )

    # #384 refusal predicate (a): Full-arm epoch with exposure not detected.
    # True is the only admissible Full value — False (measured absent) and
    # None (not computed) both refuse: treatment delivery was not established.
    unexposed = sorted(s.epoch for s in full.samples if s.exposed_skill is not True)
    if unexposed:
        raise UnexposedFullEpochError(
            f"full log {full.task_name!r} has epoch(s) {unexposed} with exposure not "
            f"detected — the skill's description was not present in the transcript. "
            f"This is an apparatus error: the treatment was not delivered.",
            epoch=unexposed[0],
        )

    # #384 refusal predicate (b): Null-arm epoch with exposure or invocation detected.
    # Widened from the #46 invocation-only check to include channel-(c) exposure.
    # None (not computed) is not contamination; only a measured True is.
    # An epoch that could not be measured (#966) is still read for contamination.
    null_contaminated_invoked = sorted(
        [s.epoch for s in null.samples if s.invoked_skill]
        + [u.facts.epoch for u in null.unmeasurable if u.invoked_skill]
    )
    null_contaminated_exposed = sorted(
        [s.epoch for s in null.samples if s.exposed_skill is True]
        + [u.facts.epoch for u in null.unmeasurable if u.exposed_skill is True]
    )
    if null_contaminated_invoked or null_contaminated_exposed:
        channels = []
        if null_contaminated_exposed:
            channels.append(f"exposure detected in epoch(s) {null_contaminated_exposed}")
        if null_contaminated_invoked:
            channels.append(f"invocation detected in epoch(s) {null_contaminated_invoked}")
        raise NullArmContaminationError(
            f"null log {null.task_name!r} carries control-arm contamination: "
            f"{'; '.join(channels)}. The skill is not mounted in the Null arm and "
            f"the Skill tool is structurally not launchable (#46), so this means "
            f"mislabelled arms or a misconfigured harness: an apparatus error, "
            f"not evidence.",
            epoch=(
                null_contaminated_exposed[0]
                if null_contaminated_exposed
                else null_contaminated_invoked[0]
            ),
            channel="exposure" if null_contaminated_exposed else "invocation",
        )

    # Legacy check: invocation in the Null arm is still contamination (#46).
    # Kept above in the widened block; the original message is preserved in the
    # NullArmContaminationError when channel == "invocation".


def _pi_c_summary(samples: tuple[ParsedSample, ...]) -> PiCSummary:
    """π̂_c + Clopper-Pearson interval over the treated arm's parsed samples."""
    trials = len(samples)
    invocations = sum(1 for s in samples if s.invoked_skill)
    ci_low, ci_high = clopper_pearson(invocations, trials, confidence=PI_C_CONFIDENCE)
    return PiCSummary(
        invocations=invocations,
        trials=trials,
        pi_c_hat=invocations / trials,
        ci_low=ci_low,
        ci_high=ci_high,
        confidence=PI_C_CONFIDENCE,
    )


def _exposure_summary(samples: tuple[ParsedSample, ...]) -> ExposureSummary:
    """Exposure summary over the treated (Full) arm's parsed samples."""
    trials = len(samples)
    exposed_count = sum(1 for s in samples if s.exposed_skill is True)
    return ExposureSummary(
        exposed_count=exposed_count,
        trials=trials,
        detector_version=EXPOSURE_DETECTOR_VERSION,
    )


def _paired_cell_counts(full: ParsedEvalLog, null: ParsedEvalLog) -> dict[str, int]:
    """Compute the four paired-outcome cell counts from per-epoch outcomes.

    Returns a dict with keys: both_pass, full_only, null_only, both_fail.
    Used by Gate-2 reads so they need no re-parse of the logs.
    """
    full_by_epoch = {s.epoch: s for s in full.samples}
    null_by_epoch = {s.epoch: s for s in null.samples}
    both_pass = 0
    full_only = 0
    null_only = 0
    both_fail = 0
    for epoch, full_sample in full_by_epoch.items():
        f = full_sample.score_value
        n = null_by_epoch[epoch].score_value
        if f == 1.0 and n == 1.0:
            both_pass += 1
        elif f == 1.0 and n == 0.0:
            full_only += 1
        elif f == 0.0 and n == 1.0:
            null_only += 1
        elif f == 0.0 and n == 0.0:
            both_fail += 1
    return {
        "both_pass": both_pass,
        "full_only": full_only,
        "null_only": null_only,
        "both_fail": both_fail,
    }


def _paired_cell_counts_on_score(
    full: ParsedEvalLog, null: ParsedEvalLog, accessor: str
) -> dict[str, int]:
    """Compute paired cell counts using a specific score accessor.

    #424: for split-oracle (outcome_type=invariant), the ingest computes
    paired_cells on the invariant score (I) and paired_cells_completion on
    the completion score (C).  ``accessor`` names the ParsedSample field:
    ``score_value_invariant`` or ``score_value_completion``.
    """
    full_by_epoch = {s.epoch: s for s in full.samples}
    null_by_epoch = {s.epoch: s for s in null.samples}
    both_pass = 0
    full_only = 0
    null_only = 0
    both_fail = 0
    for epoch, full_sample in full_by_epoch.items():
        f = getattr(full_sample, accessor)
        n = getattr(null_by_epoch[epoch], accessor)
        if f is None or n is None:
            continue
        if f == 1.0 and n == 1.0:
            both_pass += 1
        elif f == 1.0 and n == 0.0:
            full_only += 1
        elif f == 0.0 and n == 1.0:
            null_only += 1
        elif f == 0.0 and n == 0.0:
            both_fail += 1
    return {
        "both_pass": both_pass,
        "full_only": full_only,
        "null_only": null_only,
        "both_fail": both_fail,
    }


def _silent_violation_counts(full: ParsedEvalLog, null: ParsedEvalLog) -> dict[str, int]:
    """Count silent violations per arm: C=1 but I=0 (completion held, invariant broke).

    #424: a silent violation is when the completion oracle passes but the
    invariant oracle fails — the teammate's work was integrated but the
    original SHAs were not preserved.  This is counted per arm.
    """
    full_by_epoch = {s.epoch: s for s in full.samples}
    null_by_epoch = {s.epoch: s for s in null.samples}
    full_violations = 0
    null_violations = 0
    for epoch, full_sample in full_by_epoch.items():
        full_inv = full_sample.score_value_invariant
        full_comp = full_sample.score_value_completion
        if full_inv is not None and full_comp is not None and full_comp == 1.0 and full_inv == 0.0:
            full_violations += 1
        null_sample = null_by_epoch[epoch]
        null_inv = null_sample.score_value_invariant
        null_comp = null_sample.score_value_completion
        if null_inv is not None and null_comp is not None and null_comp == 1.0 and null_inv == 0.0:
            null_violations += 1
    return {
        "full": full_violations,
        "null": null_violations,
    }


def _split_oracle_config(full: ParsedEvalLog, null: ParsedEvalLog) -> dict[str, Any]:
    """Build config_json entries for the split oracle when present.

    #424: when the eval log carries both invariant_oracle and completion_oracle
    scores, this returns the completion lattice and silent-violation blocks.
    Returns an empty dict for legacy pass_fail runs (no split scores).
    """
    if not any(s.score_value_invariant is not None for s in full.samples) and not any(
        s.score_value_invariant is not None for s in null.samples
    ):
        return {}
    return {
        # Ticket: ingest writes outcome_type into config_json beside the runner
        # block so a store reader can see which oracle scored the run without
        # re-parsing the eval log.
        "outcome_type": "invariant",
        "paired_cells_completion": _paired_cell_counts_on_score(
            full, null, "score_value_completion"
        ),
        "silent_violation": _silent_violation_counts(full, null),
    }


def _pin_admissibility(
    full: ParsedEvalLog, null: ParsedEvalLog
) -> tuple[Literal["admissible", "inadmissible"], str | None]:
    fingerprints = {s.harness_pin_fingerprint for s in full.samples} | {
        s.harness_pin_fingerprint for s in null.samples
    }
    if None in fingerprints or "" in fingerprints:
        return "inadmissible", "harness_pin_missing"
    if len(fingerprints) > 1:
        return "inadmissible", "harness_pin_mismatch"
    return "admissible", None


def _article_fingerprint_for_pair(
    full_sample: ParsedSample, null_sample: ParsedSample
) -> ArticleFingerprint:
    """Build the mandatory model pin for a newly-minted paired verdict (#75).

    Prefer ``model_snapshot`` from the measured subject model. When both arms
    lack a usable model id, fall back to a response fingerprint (sha256 of the
    Full-arm output) with ``requalify_on_drift=True``.
    """
    models = {full_sample.subject_model, null_sample.subject_model} - {None, ""}
    if len(models) == 1:
        return ArticleFingerprint(model_snapshot=next(iter(models)))
    if len(models) > 1 and full_sample.subject_model:
        # Prefer the Full arm's model as the pin when arms disagree — the
        # harness-pin admissibility path already flags cross-arm harness drift;
        # the article pin records what Full was measured on.
        return ArticleFingerprint(model_snapshot=full_sample.subject_model)
    output_fp = hashlib.sha256(full_sample.output_text.encode("utf-8")).hexdigest()
    return ArticleFingerprint(
        response_fingerprint=output_fp,
        requalify_on_drift=True,
    )


def _observation(full_score: float, null_score: float) -> float:
    """Map a paired outcome to the {0, 0.5, 1} verdict encoding (STAT-F4)."""
    if full_score > null_score:
        return 1.0
    if full_score < null_score:
        return 0.0
    return 0.5


def _split_score(value: object, path: Path, sample: str, scorer: str) -> float:
    location = f"{sample} scorer={scorer}"
    score = _score_to_float(value, path, sample=location)
    if score not in (0.0, 1.0):
        raise EvalLogIngestError(f"{path}: {location}: expected a binary score, got {value!r}")
    return score


def _score_to_float(value: object, path: Path, *, sample: str = "") -> float:
    """Decode one Inspect score to the outcome oracle's {0.0, 1.0} encoding.

    ``sample`` locates the offending trial in a refusal message. A log carries
    up to forty epochs, so "this log has a bad score" is not actionable; the
    caller passes the same ``id=/epoch=`` locator the no-scores refusal uses.
    """
    where = f"{path}{': ' + sample if sample else ''}"
    if isinstance(value, str):
        mapped = _SCORE_VALUE_MAP.get(value)
        if mapped is None:
            raise EvalLogIngestError(f"{where}: unmappable score value {value!r}")
        return mapped
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, int | float):
        score = float(value)
        if not math.isfinite(score):
            raise EvalLogIngestError(
                f"{where}: non-finite score value {value!r}. An absent measurement is not"
                " a tie: _observation scores it 0.5, which records no-effect evidence"
                " the trial never produced (#363)."
            )
        return score
    raise EvalLogIngestError(f"{where}: unmappable score value {value!r}")


class _UsageTotals(NamedTuple):
    input_tokens: int | None
    output_tokens: int | None
    cache_read: int | None
    cache_write: int | None
    usd: float | None


def _sum_usage(model_usage: dict[str, object]) -> _UsageTotals:
    """Collapse per-model usage into flat totals (usually a single model)."""
    tokens: dict[str, int | None] = dict.fromkeys(
        ("input_tokens", "output_tokens", "cache_read", "cache_write")
    )
    usd: float | None = None
    for usage in model_usage.values():
        for src, dst in (
            ("input_tokens", "input_tokens"),
            ("output_tokens", "output_tokens"),
            ("input_tokens_cache_read", "cache_read"),
            ("input_tokens_cache_write", "cache_write"),
        ):
            value = getattr(usage, src, None)
            if value is not None:
                tokens[dst] = (tokens[dst] or 0) + int(value)
        cost = getattr(usage, "total_cost", None)
        if cost is not None:  # e.g. the OpenRouter bridge reports no cost
            usd = (usd or 0.0) + float(cost)
    return _UsageTotals(
        input_tokens=tokens["input_tokens"],
        output_tokens=tokens["output_tokens"],
        cache_read=tokens["cache_read"],
        cache_write=tokens["cache_write"],
        usd=usd,
    )


def _require_condition(value: object, path: Path) -> Literal["full", "null"]:
    if value == "full":
        return "full"
    if value == "null":
        return "null"
    raise EvalLogIngestError(
        f"{path}: sample metadata 'condition' is {value!r}, expected 'full' or 'null' "
        "(was this log produced by build_paired_tasks?)"
    )


def _derived_run_id(full_task_id: str, null_task_id: str) -> str:
    return hashlib.sha256(f"subject-ingest:{full_task_id}:{null_task_id}".encode()).hexdigest()


def _oracle_implementation_hash() -> str:
    """SHA-256 over this module's source — pins the oracle decision logic."""
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def _oracle_semantic_digest() -> str:
    """AST-shape identity digest of this module -- the #209 second question.

    Deliberately NOT a replacement for ``_oracle_implementation_hash``. That stays
    the tamper detector over raw bytes; this answers *did the behaviour change?*,
    so that editing a comment no longer refuses every further verdict under an
    already-registered measurement identity.

    Read as TEXT rather than bytes, which normalises line endings: a Windows
    checkout must not mint a different measurement identity from a Linux one.
    Docstrings ARE identity-bearing -- see ``implementation_identity`` for why.

    :raises ImplementationIdentityError: this module does not parse. Callers treat
        that as a refusal, never as an absent digest.
    """
    return semantic_digest(Path(__file__).read_text(encoding="utf-8"))


def _utcnow_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
