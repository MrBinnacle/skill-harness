"""Which launched epochs may enter a paired comparison (#966).

A paired outcome is scored from the final filesystem, so the text-ablation rule
(refuse a reply cut off at the token limit) does not carry over: running out of
budget can be something the skill caused, and dropping those epochs after seeing
them would bias the comparison. The rule here is registered before the run and
asks three questions of every launched epoch, never merged into one flag:

1. Is there a valid task outcome?
2. If not, why could it not be measured?
3. Was the model that answered the registered one?

An epoch enters the comparison only when its outcome is valid and its model is
verified, or is a fallback the record registered. A model that was not reported
is never treated as verified, and no field of the rule can change that. A pair
enters only when both of its epochs do. An excluded pair is reported and is never
replaced.

This module is pure: it reads no log and writes no row.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from enum import StrEnum
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

__all__ = [
    "EligibilityRuleError",
    "EpochAssessment",
    "EpochFacts",
    "ModelIdentity",
    "PairAssessment",
    "PairedEligibilityRule",
    "UnmeasurableReason",
    "assess_epoch",
    "assess_pairs",
    "normalize_stop_reason",
    "rule_from_mapping",
]

Condition = Literal["full", "null"]
ARMS: Final[tuple[Condition, Condition]] = ("full", "null")

#: Runtime words for the same stop, mapped to Inspect's vocabulary. The stored
#: stop reason stays verbatim; only the comparison with the rule uses this.
_STOP_ALIASES: Final = {
    "end_turn": "stop",
    "length": "max_tokens",
    "toolUse": "tool_calls",
    "tool_use": "tool_calls",
}
_KNOWN_STOPS: Final = frozenset({"stop", "max_tokens", "model_length", "tool_calls"}) | {
    "content_filter"
}
#: Inspect writes "unknown" for a stop it could not classify. That is a missing
#: stop reason, not a kind of stop.
_MISSING_STOPS: Final = frozenset({"", "unknown"})


class EligibilityRuleError(ValueError):
    """The registered eligibility rule is missing a field or contradicts itself."""


class UnmeasurableReason(StrEnum):
    """Why an epoch has no task outcome. None of these is a failed task."""

    HARNESS_FAILURE = "harness_failure"
    CAPTURE_UNPARSED = "capture_unparsed"
    GUARD_REFUSED = "guard_refused"
    ORACLE_FAILED = "oracle_failed"
    NO_TERMINATION_BOUNDARY = "no_termination_boundary"
    STOP_REASON_MISSING = "stop_reason_missing"
    STOP_REASON_NOT_ACCEPTED = "stop_reason_not_accepted"
    INTERRUPTED = "interrupted"


class ModelIdentity(StrEnum):
    VERIFIED = "verified"
    REGISTERED_FALLBACK = "registered_fallback"
    MISMATCH = "mismatch"
    NOT_REPORTED = "not_reported"


def normalize_stop_reason(stop_reason: str | None) -> str | None:
    """The rule's word for a runtime's stop reason, or None when none was reported."""
    if stop_reason is None or stop_reason in _MISSING_STOPS:
        return None
    return _STOP_ALIASES.get(stop_reason, stop_reason)


class PairedEligibilityRule(BaseModel):
    """The rule a paired run registers before it launches.

    ``comparison`` is ``fixed-model`` (no fallback) or ``routing-policy``, a
    different comparison that names the fallbacks it allows. There is no field
    that admits an epoch whose model was not reported.
    """

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    comparison: Literal["fixed-model", "routing-policy"]
    served_model: Annotated[str, Field(min_length=1)]
    fallback_models: tuple[str, ...] = ()
    accepted_stop_reasons: Annotated[tuple[str, ...], Field(min_length=1)]
    missing_stop_reason: Literal["exclude", "count-if-bounded"] = "exclude"

    @model_validator(mode="after")
    def _consistent(self) -> PairedEligibilityRule:
        if self.comparison == "fixed-model" and self.fallback_models:
            raise ValueError(
                "a fixed-model comparison allows no fallback; register "
                "comparison: routing-policy to name fallback_models"
            )
        if self.comparison == "routing-policy" and not self.fallback_models:
            raise ValueError("a routing-policy comparison must name its fallback_models")
        unknown = sorted(set(self.accepted_stop_reasons) - _KNOWN_STOPS)
        if unknown:
            raise ValueError(
                f"accepted_stop_reasons {unknown} are not task terminations; "
                f"choose from {sorted(_KNOWN_STOPS)}"
            )
        return self


def _names(value: object) -> object:
    """A comma-separated string (front matter) or a JSON list, as a tuple."""
    if isinstance(value, str):
        names = [name.strip() for name in value.split(",")]
        return () if names == ["none"] else tuple(name for name in names if name)
    return tuple(value) if isinstance(value, list) else value


def rule_from_mapping(raw: Mapping[str, Any]) -> PairedEligibilityRule:
    """Read a rule from a record's ``eligibility`` block or a run config.

    :raises EligibilityRuleError: a field is missing, unknown or inconsistent.
    """
    if not isinstance(raw, Mapping):
        raise EligibilityRuleError(f"eligibility must be a mapping, not {type(raw).__name__}")
    fields = dict(raw)
    for name in ("fallback_models", "accepted_stop_reasons"):
        if name in fields:
            fields[name] = _names(fields[name])
    try:
        return PairedEligibilityRule(**fields)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc']) or 'eligibility'}: {error['msg']}"
            for error in exc.errors()
        )
        raise EligibilityRuleError(problems) from exc


class EpochFacts(BaseModel):
    """What was observed about one launched epoch, before any rule is applied.

    ``failure`` is set by the lane when the measurement itself broke. The
    remaining fields are whatever was still observable. ``termination`` names the
    boundary the runtime recorded (``agent_finished`` or ``limit:<kind>``) and is
    None when no boundary was recorded; it is read from the runtime's own
    lifecycle record and never from the stop reason. ``served_models`` has one
    entry per response, None for a response that reported no model.
    """

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    condition: Condition
    epoch: int
    failure: UnmeasurableReason | None = None
    detail: str | None = None
    score: Annotated[float, Field(allow_inf_nan=False)] | None = None
    termination: str | None = None
    stop_reason: str | None = None
    served_models: tuple[str | None, ...] = ()
    input_tokens: int | None = None
    cache_read_input_tokens: int | None = None
    cache_creation_input_tokens: int | None = None
    output_tokens: int | None = None
    usd: float | None = None


class EpochAssessment(BaseModel):
    """The three answers for one epoch, plus the eligibility they imply."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    facts: EpochFacts
    unmeasurable: UnmeasurableReason | None
    identity: ModelIdentity

    @property
    def eligible(self) -> bool:
        return self.exclusion is None

    @property
    def exclusion(self) -> str | None:
        """The first reason this epoch cannot enter the comparison, or None."""
        if self.unmeasurable is not None:
            return self.unmeasurable.value
        if self.identity is ModelIdentity.MISMATCH:
            return "served_model_mismatch"
        if self.identity is ModelIdentity.NOT_REPORTED:
            return "served_model_not_reported"
        return None


def _unmeasurable(facts: EpochFacts, rule: PairedEligibilityRule) -> UnmeasurableReason | None:
    if facts.failure is not None:
        return facts.failure
    if facts.score is None:
        return UnmeasurableReason.ORACLE_FAILED
    if facts.termination is None:
        return UnmeasurableReason.NO_TERMINATION_BOUNDARY
    stop = normalize_stop_reason(facts.stop_reason)
    if stop is None:
        # Boundary and filesystem score are both established above, from sources
        # other than the stop reason.
        if rule.missing_stop_reason == "count-if-bounded":
            return None
        return UnmeasurableReason.STOP_REASON_MISSING
    if stop not in rule.accepted_stop_reasons:
        return UnmeasurableReason.STOP_REASON_NOT_ACCEPTED
    return None


def _identity(served: tuple[str | None, ...], rule: PairedEligibilityRule) -> ModelIdentity:
    # Imported here because the module pulls in both provider SDKs, and
    # ratification.py reads rules without needing either.
    from skill_harness.ablation.subject import served_as_requested

    others = [name for name in served if name and not served_as_requested(rule.served_model, name)]
    if any(
        not any(served_as_requested(allowed, name) for allowed in rule.fallback_models)
        for name in others
    ):
        return ModelIdentity.MISMATCH
    if not served or not all(served):
        return ModelIdentity.NOT_REPORTED
    return ModelIdentity.REGISTERED_FALLBACK if others else ModelIdentity.VERIFIED


def assess_epoch(facts: EpochFacts, rule: PairedEligibilityRule) -> EpochAssessment:
    return EpochAssessment(
        facts=facts,
        unmeasurable=_unmeasurable(facts, rule),
        identity=_identity(facts.served_models, rule),
    )


class PairAssessment(BaseModel):
    """Every launched pair of one study under one rule."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    rule: PairedEligibilityRule
    full: tuple[EpochAssessment, ...]
    null: tuple[EpochAssessment, ...]

    @property
    def eligible_epochs(self) -> frozenset[int]:
        arms = ({a.facts.epoch for a in arm if a.eligible} for arm in (self.full, self.null))
        return frozenset.intersection(*(frozenset(epochs) for epochs in arms))

    def block(self) -> dict[str, Any]:
        """The ``config_json["eligibility"]`` block a report is printed from.

        The excluded pairs are listed one by one, with each arm's reason, because
        equal exclusion counts on the two arms do not show that the exclusions
        were harmless.
        """
        eligible = self.eligible_epochs
        null_by_epoch = {a.facts.epoch: a for a in self.null}
        return {
            "rule": self.rule.model_dump(mode="json"),
            "attempted_pairs": len(self.full),
            "eligible_pairs": len(eligible),
            "arms": {arm: _arm_block(getattr(self, arm)) for arm in ARMS},
            "excluded_pairs": [
                {
                    "epoch": a.facts.epoch,
                    "full": a.exclusion,
                    "null": null_by_epoch[a.facts.epoch].exclusion,
                }
                for a in self.full
                if a.facts.epoch not in eligible
            ],
        }


def _arm_block(arm: tuple[EpochAssessment, ...]) -> dict[str, Any]:
    def count(values: Iterable[str]) -> dict[str, int]:
        return dict(sorted(Counter(values).items()))

    return {
        "attempted": len(arm),
        "eligible": sum(a.eligible for a in arm),
        "outcome": count("valid" if a.unmeasurable is None else "unmeasurable" for a in arm),
        "model_identity": count(a.identity.value for a in arm),
        "stop_reason": count(a.facts.stop_reason or "not_reported" for a in arm),
        "served_model": count(
            name
            for a in arm
            for name in {served or "not_reported" for served in a.facts.served_models or (None,)}
        ),
        "excluded": count(a.exclusion for a in arm if a.exclusion is not None),
    }


def assess_pairs(facts: Iterable[EpochFacts], rule: PairedEligibilityRule) -> PairAssessment:
    """Assess both arms. Every epoch must have a record on each arm.

    :raises ValueError: an epoch is missing from one arm or recorded twice.
    """
    arms: dict[str, list[EpochAssessment]] = {"full": [], "null": []}
    for item in sorted(facts, key=lambda f: f.epoch):
        arms[item.condition].append(assess_epoch(item, rule))
    epochs = {arm: [a.facts.epoch for a in rows] for arm, rows in arms.items()}
    if epochs["full"] != epochs["null"] or len(set(epochs["full"])) != len(epochs["full"]):
        raise ValueError(f"epochs are not paired: full={epochs['full']} null={epochs['null']}")
    return PairAssessment(rule=rule, full=tuple(arms["full"]), null=tuple(arms["null"]))
