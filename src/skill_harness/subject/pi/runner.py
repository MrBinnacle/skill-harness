"""The Pi paired-lane production driver: the one path from spec to evidence.

This module is the missing driver, not a new abstraction. Before it existed
the Pi lane was a set of individually-tested building blocks with no caller:
``run_epoch`` had zero callers anywhere in the repository, and the two
pre-spend controls (``verify_parser_identity``, ``verify_pair_symmetry``)
were exported, unit-tested, and invoked by nothing. Their docstrings
described a pre-spend guarantee that no executable path delivered.

``run_paired_evaluation`` is that path. It owns sequencing and refusal only;
every check it performs is an existing function called by name. It
deliberately implements no scientific semantics of its own: evidence
admissibility, exposure, Null contamination, pair validity, scoring and
Gate-2 all remain downstream, behind ``write_paired_evidence``, which this
module treats as the scientific boundary.

The lifecycle, and the invariant that orders it:

    PRE-SPEND ......... parser identity, runtime version, both rosters,
                        cross-arm symmetry, arm-shared pin
    LAUNCH RECORD ..... one attempt row, committed before each subprocess (#966)
    SPEND ............. the Pi subprocess, once per (epoch, arm)
    EACH EPOCH ........ before its launch: the runtime version and every SKILL.md
                        again (#770, #890); after it: every SKILL.md, and no
                        secret value in the output (#891)
    SETTLEMENT ........ oracle, capture parse, then how the epoch ended and what
                        it cost, committed before the next epoch
    POST-SPEND ........ ParsedEvalLog, ingest

An epoch that cannot be measured is settled with its reason and its pair is left
out of the comparison. It is never replaced and never scored as a fail. If the
process dies, ``recover_paired_evaluation`` settles what was left open and
finishes the ingest from the stored artifacts, without launching anything.

The supported apparatus checks happen above the SPEND line.
``validate_pre_spend`` is the driver's dry-run mode. It does not qualify
the scientific design or authorize spend. Execution repeats these checks
against its actual inputs; a prior dry-run report cannot bypass them.

Two structural constraints come from the layers this driver sits between,
and both shape the spec rather than being worked around:

``pin.cwd`` is part of the arm-shared fingerprint, and
``ingest._pin_admissibility`` writes every verdict of a run inadmissible
when the fingerprints of the two arms differ. So both arms run in ONE
workspace path, re-materialised from ``workspace_template`` before each
epoch, rather than in per-arm directories. Identical environment across
arms is therefore a property of the layout, not of operator discipline.

``build_roster`` validates one arm in isolation; the Full-vs-Null
comparison lives only in ``verify_pair_symmetry``. The driver calls both,
and calls symmetry before the first subprocess starts.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from skill_harness.ablation.subject import served_as_requested
from skill_harness.storage.repositories.evidence.metric_versions import (
    UnauditedSuccessorError,
    refuse_unaudited_successor,
)
from skill_harness.storage.repositories.evidence.paired_attempts import (
    insert_attempt,
    list_attempts,
    rule_to_json,
    settle_attempt,
    settled_facts,
)
from skill_harness.storage.transaction import writer_transaction
from skill_harness.subject.ingest import (
    _SPLIT_SCORERS,
    ORACLE_METRIC_VERSION,
    IngestResult,
    ParsedSample,
    UnmeasurableEpoch,
    write_paired_evidence,
)
from skill_harness.subject.paired_eligibility import (
    ARMS,
    EligibilityRuleError,
    EpochAssessment,
    EpochFacts,
    PairedEligibilityRule,
    UnmeasurableReason,
    assess_epoch,
    rule_from_mapping,
)
from skill_harness.subject.pi.launcher import (
    CAPTURE_EXTENSION_PATH,
    ContainerSpec,
    LaunchSpec,
    PiLaunchError,
    build_runner_block,
    measure_pi_version,
    run_epoch,
    run_oracle_command,
    verify_pair_symmetry,
    verify_parser_identity,
)
from skill_harness.subject.pi.parser import (
    CaptureIncompleteError,
    EpochSpec,
    PiParseError,
    build_parsed_log,
    parse_epoch,
    salvage_epoch,
)
from skill_harness.subject.pi.pin import BaselineSkill, PiHarnessPin
from skill_harness.subject.pi.roster import PiRosterError, RosterEntry, build_roster

__all__ = [
    "EligibilityNotRegisteredError",
    "EpochExecutionError",
    "PairedRunSpec",
    "PiPairedRunError",
    "PreSpendValidation",
    "RecoveryError",
    "RecoveryReport",
    "RuntimeVersionMismatchError",
    "SecretInEvidenceError",
    "SkillChangedDuringRunError",
    "SplitOracleUnsupportedError",
    "StudyAlreadyLaunchedError",
    "UnregisteredMetricVersionError",
    "recover_paired_evaluation",
    "run_paired_evaluation",
    "spec_from_config",
    "validate_pre_spend",
]


class PiPairedRunError(Exception):
    """Base apparatus refusal for the paired driver.

    Apparatus errors only. Scientific refusals (unexposed Full epoch, Null
    contamination, pair mismatch) are raised downstream by the existing
    ingest layer and are deliberately not re-implemented here.
    """


class RuntimeVersionMismatchError(PiPairedRunError):
    """The live Pi runtime is not the declared one, or not the one the run started with.

    Checked before spend, and before and after every launch.
    """


class SkillChangedDuringRunError(PiPairedRunError):
    """A roster member's SKILL.md is no longer the file the pre-spend check read (#890)."""


class SecretInEvidenceError(PiPairedRunError):
    """A provider secret appears in what the run would store (#891).

    The message names the variable and never carries its value, so it is not a
    ``PiParseError``: the CLI hides the text of those, and the operator needs this one.
    """


class UnregisteredMetricVersionError(PiPairedRunError):
    """The evidence store is audited at another metric version. Refuses before spend."""


class SplitOracleUnsupportedError(PiPairedRunError):
    """The spec names a split-oracle scorer. Refuses before spend."""


class EligibilityNotRegisteredError(PiPairedRunError):
    """The spec registers no usable eligibility rule. Refuses before spend."""


class StudyAlreadyLaunchedError(PiPairedRunError):
    """This artifact root already holds launched epochs. Refuses before spend."""


class EpochExecutionError(PiPairedRunError):
    """Neither epoch of the first pair could be measured, so the run stops.

    The apparatus is broken before it has produced any evidence. Both epochs are
    already settled with their cost.
    """


class RecoveryError(PiPairedRunError):
    """The stored attempts cannot be recovered under this spec."""


@dataclass(frozen=True)
class PairedRunSpec:
    """The complete declared inputs for one Pi paired evaluation.

    Everything is pinned or derived; nothing is read from the ambient
    environment. ``declared_parser_identity`` is the ratified identity a
    sized run must match; ``None`` is the apparatus-smoke posture, in which
    the live identity is measured and recorded instead of compared.
    """

    pi_bin: str
    provider: str
    model: str
    thinking_level: str
    tool_allowlist: tuple[str, ...]
    baseline_dirs: tuple[Path, ...]
    treatment_dir: Path
    skill_name: str
    prompt: str
    oracle_command: str
    workspace_template: Path
    workspace: Path
    artifact_root: Path
    n_pairs: int
    declared_env: Mapping[str, str]
    secret_env: Mapping[str, str]
    container: ContainerSpec | None
    expected_runtime_version: str | None
    declared_parser_identity: Mapping[str, str] | None
    route: str
    rat_fields: Mapping[str, str] | None = None
    scorer_name: str = "command_succeeds"
    timeout_s: int = 1800
    oracle_timeout_s: int = 600
    eligibility: PairedEligibilityRule | None = None

    @property
    def study_id(self) -> str:
        """The id this run's attempts are stored under: one artifact root, one study."""
        root = str(self.artifact_root.resolve())
        return "pi:" + hashlib.sha256(root.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class RecoveryReport:
    """What recovery found and did. ``result`` is None when no evidence was written."""

    launched: int
    planned: int
    settled_now: int
    result: IngestResult | None


@dataclass(frozen=True)
class PreSpendValidation:
    """What the pre-spend gate established, and nothing it did not.

    Returned by ``validate_pre_spend``. It describes the inputs and
    environment at the time of the check, not a later execution, so the
    driver computes its own and accepts none from a caller.
    """

    parser: Mapping[str, str]
    runtime_version: str
    full_roster: tuple[RosterEntry, ...]
    null_roster: tuple[RosterEntry, ...]
    treatment: RosterEntry
    pin: PiHarnessPin
    checks: tuple[str, ...] = field(default=())


def _pin_for(
    spec: PairedRunSpec, runtime_version: str, baseline: tuple[RosterEntry, ...]
) -> PiHarnessPin:
    """The arm-shared pin.

    The treatment is excluded by construction (see ``pin.py``): including it
    would make the two arms' fingerprints differ and write every verdict
    inadmissible. ``cwd`` is the shared workspace, which is why both arms
    run in one.
    """
    container = spec.container
    return PiHarnessPin(
        harness="pi",
        runtime_version=runtime_version,
        provider=spec.provider,
        model=spec.model,
        thinking_level=spec.thinking_level,
        tool_allowlist=tuple(spec.tool_allowlist),
        cwd=str(spec.workspace),
        image_digest=(
            container.image_digest if container is not None else "local-host:no-container"
        ),
        network_policy=(container.network_policy if container is not None else "host-default"),
        declared_env=dict(spec.declared_env),
        secret_env_names=tuple(sorted(spec.secret_env)),
        baseline_roster=tuple(
            BaselineSkill(e.name, str(e.path), e.skill_md_sha256) for e in baseline
        ),
        capture_extension_sha256=hashlib.sha256(CAPTURE_EXTENSION_PATH.read_bytes()).hexdigest(),
    )


def validate_pre_spend(spec: PairedRunSpec) -> PreSpendValidation:
    """Check parser, runtime and roster without a provider request. Fail-closed.

    Ordered cheapest-first so the most common misconfiguration refuses
    before anything is executed at all:

    1. the scorer name, which must not name the split oracle, and the
       registered eligibility rule (no subprocess);
    2. parser/capture identity vs the declared identity (no subprocess);
    3. the live runtime version (``pi --version`` is a subprocess, but not a
       provider request: it measures the binary and spends nothing);
    4. each arm's roster, built and validated independently;
    5. cross-arm symmetry, which no other caller performs;
    6. the arm-shared pin, constructed once and reused by both arms, which must
       not hold a ``secret_env`` value.

    :raises SplitOracleUnsupportedError: the spec names a split-oracle scorer,
        which one oracle command cannot satisfy.
    :raises EligibilityNotRegisteredError: the spec registers no eligibility
        rule, or one for a model this run does not launch.
    :raises ParserIdentityMismatchError: the live evidence pipeline is not
        the declared one.
    :raises RuntimeVersionMismatchError: the live runtime is not the pinned
        one.
    :raises PiRosterError: an arm's roster is invalid, or the two arms are
        not Full = Null + treatment.
    :raises SecretInEvidenceError: the pin holds a ``secret_env`` value.
    """
    if spec.scorer_name in _SPLIT_SCORERS:
        raise SplitOracleUnsupportedError(
            f"scorer_name {spec.scorer_name!r} names the registered split oracle, which "
            f"requires both {sorted(_SPLIT_SCORERS)} scores; a Pi spec carries one "
            "oracle_command, so REFUSE before spend"
        )

    if spec.eligibility is None:
        raise EligibilityNotRegisteredError(
            "the config registers no 'eligibility' block; the comparison, the served model, "
            "any allowed fallback and the accepted stop reasons must be registered before "
            "the run (#966)"
        )
    if not served_as_requested(spec.model, spec.eligibility.served_model):
        raise EligibilityNotRegisteredError(
            f"eligibility.served_model {spec.eligibility.served_model!r} is not the model "
            f"this run launches ({spec.model!r}); every epoch would be excluded (#966)"
        )

    parser = verify_parser_identity(spec.declared_parser_identity)

    runtime_version = measure_pi_version(spec.pi_bin, container=spec.container)
    if (
        spec.expected_runtime_version is not None
        and runtime_version != spec.expected_runtime_version
    ):
        raise RuntimeVersionMismatchError(
            f"live Pi runtime {runtime_version!r} != declared "
            f"{spec.expected_runtime_version!r}; the subject is not the pinned "
            "one, so REFUSE"
        )

    full_roster = build_roster(tuple(spec.baseline_dirs), spec.treatment_dir, "full")
    null_roster = build_roster(tuple(spec.baseline_dirs), None, "null")
    treatment = full_roster[-1]
    verify_pair_symmetry(full_roster, null_roster, treatment)

    pin = _pin_for(spec, runtime_version, null_roster)
    # The pin is stored with every epoch, so a secret in it would be refused after spend.
    pinned = pin.canonical_json()
    for name, value in spec.secret_env.items():
        if value and json.dumps(value)[1:-1] in pinned:
            raise SecretInEvidenceError(
                f"the value of {name} also appears in the harness pin, which is stored with "
                "every epoch (its paths, declared_env, model or versions). If it is not a "
                "secret, move it from secret_env_names to declared_env"
            )

    return PreSpendValidation(
        parser=parser,
        runtime_version=runtime_version,
        full_roster=full_roster,
        null_roster=null_roster,
        treatment=treatment,
        pin=pin,
        checks=(
            "eligibility_registered",
            "parser_identity",
            "runtime_version",
            "roster_full",
            "roster_null",
            "pair_symmetry",
            "pin_constructed",
        ),
    )


def _refuse_changed_skills(spec: PairedRunSpec, validated: PreSpendValidation) -> None:
    """Refuse when any roster member differs from the pre-spend roster (#890).

    The Full roster holds every member of both arms. Only each SKILL.md is
    hashed, so an edit to a sibling file, or one undone between two checks, is
    not seen.
    """
    live = build_roster(tuple(spec.baseline_dirs), spec.treatment_dir, "full")
    changed = [old.name for old, new in zip(validated.full_roster, live, strict=True) if old != new]
    if changed:
        raise SkillChangedDuringRunError(
            f"SKILL.md changed after the pre-spend check for {', '.join(changed)}; the pin "
            "records the earlier file, so REFUSE"
        )


def _refuse_changed_apparatus(spec: PairedRunSpec, validated: PreSpendValidation) -> None:
    """Run before and after each launch: same runtime (#770), same skills (#890)."""
    live = measure_pi_version(spec.pi_bin, container=spec.container)
    if live != validated.pin.runtime_version:
        raise RuntimeVersionMismatchError(
            f"live Pi runtime {live!r} != {validated.pin.runtime_version!r}, measured when this "
            "run started; REFUSE"
        )
    _refuse_changed_skills(spec, validated)


def _without_secrets(spec: PairedRunSpec, text: str) -> str:
    for name, value in spec.secret_env.items():
        if value:
            text = text.replace(value, f"[{name}]")
    return text


def _refuse_secrets(spec: PairedRunSpec, sample: ParsedSample) -> None:
    """Refuse a sample that holds a secret value verbatim. An encoded one is not seen."""
    stored = [
        text
        for value in sample.model_dump().values()
        for text in (value if isinstance(value, tuple) else (value,))
        if isinstance(text, str)
    ]
    for name, secret in spec.secret_env.items():
        if secret and any(secret in text for text in stored):
            raise SecretInEvidenceError(
                f"the value of {name} appears in an epoch's output; "
                "nothing was written to the evidence store. The session and capture files "
                "under artifact_root still hold it: rotate the key, then delete them"
            )


def _materialize_workspace(template: Path, workspace: Path) -> None:
    """Re-create the epoch's cwd from the template. Same for both arms."""
    if workspace.exists():
        shutil.rmtree(workspace)
    shutil.copytree(template, workspace)


def _apparatus_sha256(spec: PairedRunSpec, validated: PreSpendValidation) -> str:
    """One digest of everything that decides what an epoch of this run measures."""
    parts = {
        "pin": validated.pin.fingerprint(),
        "parser": validated.parser["content_hash"],
        "treatment": validated.treatment.skill_md_sha256,
        "prompt": spec.prompt,
        "scorer_name": spec.scorer_name,
        "oracle_command": spec.oracle_command,
    }
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class _Epoch:
    """One launched epoch: a parsed sample and its session, or why there is none."""

    facts: EpochFacts
    sample: ParsedSample | None = None
    session_id: str | None = None


def _epoch_dirs(
    spec: PairedRunSpec, condition: Literal["full", "null"], epoch: int
) -> tuple[Path, Path]:
    root = spec.artifact_root / f"epoch-{epoch:03d}"
    return root / condition, root / f"{condition}-session"


def _salvage(spec: PairedRunSpec, condition: Literal["full", "null"], epoch: int) -> dict[str, Any]:
    """What an unmeasured epoch still shows, with any secret value replaced by its name."""
    facts = salvage_epoch(*_epoch_dirs(spec, condition, epoch))
    return {
        key: _without_secrets(spec, value)
        if isinstance(value, str)
        else tuple(_without_secrets(spec, v) if isinstance(v, str) else v for v in value)
        if isinstance(value, tuple)
        else value
        for key, value in facts.items()
    }


def _parse(
    spec: PairedRunSpec,
    validated: PreSpendValidation,
    *,
    condition: Literal["full", "null"],
    epoch: int,
    score: float,
) -> _Epoch:
    """Parse one epoch's artifacts with its oracle score.

    The runtime's own session id is kept because ``build_parsed_log`` derives
    ``task_id`` from it: a re-ingested pair then reproduces the same run id, and
    ``AlreadyIngestedError`` keeps its meaning.
    """
    sample, report = parse_epoch(
        EpochSpec(
            artifact_dir=_epoch_dirs(spec, condition, epoch)[0],
            condition=condition,
            epoch=epoch,
            scorer_name=spec.scorer_name,
            score_value=score,
            skill_name=spec.skill_name,
            skill_dir=spec.treatment_dir,
            pin=validated.pin,
            expected_roster=(
                validated.full_roster if condition == "full" else validated.null_roster
            ),
            expected_provider=spec.provider,
            expected_model=spec.model,
            expected_thinking_level=spec.thinking_level,
        )
    )
    _refuse_secrets(spec, sample)
    return _Epoch(
        facts=EpochFacts(
            condition=condition,
            epoch=epoch,
            score=sample.score_value,
            termination=sample.termination,
            stop_reason=sample.stop_reason,
            served_models=sample.served_models,
            input_tokens=sample.input_tokens,
            cache_read_input_tokens=sample.cache_read_input_tokens,
            cache_creation_input_tokens=sample.cache_creation_input_tokens,
            output_tokens=sample.output_tokens,
            usd=sample.usd,
        ),
        sample=sample,
        session_id=report.session_id,
    )


def _run_one_epoch(
    spec: PairedRunSpec,
    validated: PreSpendValidation,
    conn: sqlite3.Connection,
    *,
    condition: Literal["full", "null"],
    epoch: int,
) -> tuple[_Epoch, EpochAssessment]:
    """Record the launch, spend on one epoch, then settle how it ended.

    An epoch that could not be measured is settled and returned. A guard that
    refuses the whole run (roster, contamination, launch identity, a skill edited
    during the epoch, a secret in the output) and a runtime that cannot start are
    settled too, and then re-raised. An apparatus that changed since the pre-spend
    check is refused before the launch is recorded.
    """
    rule = spec.eligibility
    assert rule is not None  # validate_pre_spend refuses None
    artifact_dir, session_dir = _epoch_dirs(spec, condition, epoch)

    _refuse_changed_apparatus(spec, validated)
    _materialize_workspace(spec.workspace_template, spec.workspace)

    launch_spec = LaunchSpec(
        pi_bin=spec.pi_bin,
        provider=spec.provider,
        model=spec.model,
        thinking_level=spec.thinking_level,
        tool_allowlist=tuple(spec.tool_allowlist),
        baseline_dirs=tuple(spec.baseline_dirs),
        treatment_dir=spec.treatment_dir if condition == "full" else None,
        condition=condition,
        prompt=spec.prompt,
        workspace=spec.workspace,
        artifact_dir=artifact_dir,
        session_dir=session_dir,
        declared_env=spec.declared_env,
        secret_env=spec.secret_env,
        container=spec.container,
        expected_runtime_version=spec.expected_runtime_version,
        timeout_s=spec.timeout_s,
    )
    with writer_transaction(conn):
        insert_attempt(
            conn,
            study_id=spec.study_id,
            lane="pi",
            skill_name=spec.skill_name,
            condition=condition,
            epoch=epoch,
            planned_pairs=spec.n_pairs,
            requested_model=f"{spec.provider}/{spec.model}",
            rule=rule,
            stage="launch",
            apparatus_sha256=_apparatus_sha256(spec, validated),
        )

    def settle(ended: _Epoch) -> tuple[_Epoch, EpochAssessment]:
        assessment = assess_epoch(ended.facts, rule)
        with writer_transaction(conn):
            settle_attempt(conn, study_id=spec.study_id, assessment=assessment, settled_by="run")
        return ended, assessment

    def failed(reason: UnmeasurableReason, detail: str) -> tuple[_Epoch, EpochAssessment]:
        return settle(
            _Epoch(
                EpochFacts(
                    condition=condition,
                    epoch=epoch,
                    failure=reason,
                    detail=_without_secrets(spec, detail)[:500],
                    **_salvage(spec, condition, epoch),
                )
            )
        )

    # -----------------------------------------------------------------
    # SPEND. Every check above this line has already run and passed.
    # Nothing below it may gate the launch, because the launch has
    # happened; from here the epoch is settled whatever it did.
    # -----------------------------------------------------------------
    try:
        launch = run_epoch(launch_spec, validated.pin)
    except subprocess.TimeoutExpired:
        return failed(
            UnmeasurableReason.NO_TERMINATION_BOUNDARY,
            f"killed after {spec.timeout_s}s without ending its session",
        )
    except PiLaunchError as exc:
        failed(UnmeasurableReason.HARNESS_FAILURE, str(exc))
        raise
    if launch.returncode != 0:
        return failed(UnmeasurableReason.HARNESS_FAILURE, f"exited {launch.returncode}")
    try:
        _refuse_changed_apparatus(spec, validated)
    except (SkillChangedDuringRunError, RuntimeVersionMismatchError, PiRosterError) as exc:
        failed(UnmeasurableReason.GUARD_REFUSED, f"{type(exc).__name__}: {exc}")
        raise
    except PiLaunchError as exc:
        # The version could not be read, so what ran is unknown rather than wrong.
        failed(UnmeasurableReason.HARNESS_FAILURE, str(exc))
        raise

    try:
        score = run_oracle_command(
            spec.oracle_command,
            cwd=spec.workspace,
            env=spec.declared_env,
            container=spec.container,
            timeout_s=spec.oracle_timeout_s,
        )
    except PiLaunchError as exc:
        return failed(UnmeasurableReason.ORACLE_FAILED, str(exc))

    try:
        return settle(_parse(spec, validated, condition=condition, epoch=epoch, score=score))
    except CaptureIncompleteError as exc:
        return failed(UnmeasurableReason.CAPTURE_UNPARSED, str(exc))
    except (PiParseError, SecretInEvidenceError) as exc:
        failed(UnmeasurableReason.GUARD_REFUSED, f"{type(exc).__name__}: {exc}")
        raise


def run_paired_evaluation(spec: PairedRunSpec, conn: sqlite3.Connection) -> IngestResult:
    """The one production path for a Pi paired evaluation.

    Validates, spends, parses, normalises, and hands the pair to the
    existing scientific write path. Responsibility ends at two
    ``ParsedEvalLog`` objects; which pairs are compared is decided by the
    registered rule inside ``write_paired_evidence``.

    The pre-spend checks always run here, on this spec and this environment,
    before the first epoch. No earlier result can be passed in: a dry-run
    report may describe another spec or an environment that has since
    changed. These are apparatus checks, not scientific qualification or
    spend authorization.

    :raises PiPairedRunError: any apparatus failure that stops the run.
    :raises PiParseError: a guard refused an epoch's capture.
    :raises NoEligiblePairsError: every pair was excluded. The attempts and
        their cost stay stored.
    """
    validated = validate_pre_spend(spec)
    # Before the first epoch: an audited store that has not registered this
    # build's metric version would refuse the write after the money is spent.
    _refuse_unregistered_metric(spec, conn)
    if list_attempts(conn, spec.study_id):
        raise StudyAlreadyLaunchedError(
            f"artifact root {spec.artifact_root} already holds launched epochs in this "
            f"store; recover them, or name a new artifact_root for a new run (#966)"
        )

    epochs: list[_Epoch] = []
    for epoch in range(spec.n_pairs):
        pair = [
            _run_one_epoch(spec, validated, conn, condition=condition, epoch=epoch)
            for condition in ARMS
        ]
        epochs.extend(ended for ended, _ in pair)
        if epoch == 0 and all(a.unmeasurable is not None for _, a in pair):
            reasons = "; ".join(
                f"{a.facts.condition} epoch 0: {a.unmeasurable}, "
                f"stop reason {a.facts.stop_reason or 'not reported'}"
                for _, a in pair
            )
            raise EpochExecutionError(
                f"neither epoch of the first pair could be measured, so no further epoch "
                f"was launched ({reasons})"
            )
    # Ingest hashes the treatment SKILL.md at write time; it must still be the one that ran.
    _refuse_changed_skills(spec, validated)
    return _write(spec, validated, conn, epochs)


def _refuse_unregistered_metric(spec: PairedRunSpec, conn: sqlite3.Connection) -> None:
    try:
        refuse_unaudited_successor(conn, f"subject:{spec.scorer_name}", ORACLE_METRIC_VERSION)
    except UnauditedSuccessorError as exc:
        raise UnregisteredMetricVersionError(str(exc)) from exc


def _write(
    spec: PairedRunSpec,
    validated: PreSpendValidation,
    conn: sqlite3.Connection,
    epochs: list[_Epoch],
) -> IngestResult:
    """Assemble both arms and hand them to the paired write path."""
    created = datetime.now(UTC).isoformat()
    full_log, null_log = (
        build_parsed_log(
            condition,
            tuple(e.sample for e in arm if e.sample is not None),
            session_ids=tuple(e.session_id for e in arm if e.session_id is not None),
            created=created,
            status="success",
            skill_name=spec.skill_name,
        ).model_copy(
            update={
                "unmeasurable": tuple(
                    UnmeasurableEpoch(facts=e.facts) for e in arm if e.sample is None
                )
            }
        )
        for condition, arm in (
            (condition, [e for e in epochs if e.facts.condition == condition]) for condition in ARMS
        )
    )

    runner_block: dict[str, Any] = build_runner_block(
        pin=validated.pin,
        parser=validated.parser,
        treatment=validated.treatment,
        route=spec.route,
        n_pairs=spec.n_pairs,
        rat_fields=spec.rat_fields,
    )
    assert spec.eligibility is not None
    runner_block["eligibility"] = spec.eligibility.model_dump(mode="json")
    runner_block["study_id"] = spec.study_id

    return write_paired_evidence(
        full=full_log,
        null=null_log,
        skill_dir=spec.treatment_dir,
        conn=conn,
        runner_config=runner_block,
    )


def recover_paired_evaluation(spec: PairedRunSpec, conn: sqlite3.Connection) -> RecoveryReport:
    """Finish the record of a run that stopped part-way. Launches nothing.

    Every epoch that was launched and never settled is settled as interrupted,
    with whatever cost its session file still shows; its oracle score is gone, so
    it cannot count. If every planned epoch was launched, the evidence is then
    written from the stored artifacts and scores. If some were not, no evidence is
    written: the registered number of pairs was never attempted.

    :raises RecoveryError: nothing was launched under this artifact root, the
        rule or the plan differs from the one launched, or a guard refused an
        epoch.
    :raises AlreadyIngestedError: the run was already written.
    """
    validated = validate_pre_spend(spec)
    rule = spec.eligibility
    assert rule is not None
    rows = list_attempts(conn, spec.study_id)
    if not rows:
        raise RecoveryError(f"no epoch was launched under {spec.artifact_root} in this store")
    if any(
        row["rule_json"] != rule_to_json(rule) or row["planned_pairs"] != spec.n_pairs
        for row in rows
    ):
        raise RecoveryError(
            "the eligibility rule or n_pairs differs from the one these epochs were launched "
            "under; neither can change after launch"
        )

    unsettled = [row for row in rows if row["outcome"] is None]
    with writer_transaction(conn):
        for row in unsettled:
            facts = EpochFacts(
                condition=row["condition"],
                epoch=row["epoch"],
                failure=UnmeasurableReason.INTERRUPTED,
                detail="launched, and never settled by the run",
                **_salvage(spec, row["condition"], row["epoch"]),
            )
            settle_attempt(
                conn,
                study_id=spec.study_id,
                assessment=assess_epoch(facts, rule),
                settled_by="recovery",
            )

    planned = spec.n_pairs * len(ARMS)
    if len(rows) < planned:
        return RecoveryReport(len(rows), planned, len(unsettled), None)

    settled = settled_facts(list_attempts(conn, spec.study_id))
    refused = [f for f in settled if f.failure is UnmeasurableReason.GUARD_REFUSED]
    if refused:
        raise RecoveryError(
            f"a guard refused {refused[0].condition} epoch {refused[0].epoch} "
            f"({refused[0].detail}); this run cannot become evidence"
        )
    apparatus = _apparatus_sha256(spec, validated)
    if any(row["apparatus_sha256"] != apparatus for row in rows):
        raise RecoveryError(
            "the runtime, parser, skill, prompt or oracle differs from the one these epochs "
            "were launched with, so they cannot be written as evidence for this config"
        )
    _refuse_unregistered_metric(spec, conn)
    # A stored score means the oracle ran, so the epoch parsed once and parses again.
    epochs = [
        _Epoch(facts)
        if facts.score is None
        else _parse(
            spec, validated, condition=facts.condition, epoch=facts.epoch, score=facts.score
        )
        for facts in settled
    ]
    return RecoveryReport(len(rows), planned, len(unsettled), _write(spec, validated, conn, epochs))


def spec_from_config(config: Mapping[str, Any], *, base_dir: Path) -> PairedRunSpec:
    """Build a run spec from a declared JSON config.

    Relative paths resolve against ``base_dir`` (the config file's own
    directory), so a config travels with its fixture tree and does not
    depend on the operator's cwd.

    Absent optional keys keep the spec's defaults. ``container`` is a nested
    object or absent; absent means host execution, which the pin records
    honestly as ``local-host:no-container`` rather than leaving blank.

    :raises KeyError: a required key is absent. The caller reports it; this
        function does not substitute a default for something the operator
        was required to declare.
    """

    def _path(value: str) -> Path:
        candidate = Path(value)
        return candidate if candidate.is_absolute() else (base_dir / candidate)

    container_cfg = config.get("container")
    container: ContainerSpec | None = None
    if container_cfg is not None:
        container = ContainerSpec(
            argv_prefix=tuple(container_cfg["argv_prefix"]),
            image_digest=str(container_cfg["image_digest"]),
            network_policy=str(container_cfg["network_policy"]),
        )

    try:
        eligibility = rule_from_mapping(config["eligibility"]) if "eligibility" in config else None
    except EligibilityRuleError as exc:
        raise EligibilityNotRegisteredError(f"config 'eligibility': {exc}") from exc

    secret_env_names: tuple[str, ...] = tuple(config.get("secret_env_names", ()))
    secret_env: dict[str, str] = {
        name: os.environ[name] for name in secret_env_names if name in os.environ
    }
    missing = [name for name in secret_env_names if name not in os.environ]
    if missing:
        raise PiPairedRunError(
            f"declared secret env name(s) absent from the environment: {sorted(missing)}; "
            "the epoch would run without a credential it was declared to receive"
        )

    return PairedRunSpec(
        pi_bin=str(config["pi_bin"]),
        provider=str(config["provider"]),
        model=str(config["model"]),
        thinking_level=str(config["thinking_level"]),
        tool_allowlist=tuple(config.get("tool_allowlist", ())),
        baseline_dirs=tuple(_path(d) for d in config.get("baseline_dirs", ())),
        treatment_dir=_path(str(config["treatment_dir"])),
        skill_name=str(config["skill_name"]),
        prompt=str(config["prompt"]),
        oracle_command=str(config["oracle_command"]),
        workspace_template=_path(str(config["workspace_template"])),
        workspace=_path(str(config["workspace"])),
        artifact_root=_path(str(config["artifact_root"])),
        n_pairs=int(config["n_pairs"]),
        declared_env=dict(config.get("declared_env", {})),
        secret_env=secret_env,
        container=container,
        expected_runtime_version=config.get("expected_runtime_version"),
        declared_parser_identity=config.get("declared_parser_identity"),
        route=str(config["route"]),
        rat_fields=config.get("rat_fields"),
        scorer_name=str(config.get("scorer_name", "command_succeeds")),
        eligibility=eligibility,
        timeout_s=int(config.get("timeout_s", 1800)),
        oracle_timeout_s=int(config.get("oracle_timeout_s", 600)),
    )
