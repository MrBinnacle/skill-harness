# Mutation receipt: the Pi driver's wiring, not its helpers

**Standard:** #341. **Build:** the Pi paired lane's production driver
(`src/skill_harness/subject/pi/runner.py`) and the container-boundary fix in
`launcher.py`. **Generator:** `scripts/mutation_receipt.py --select mr-`.
**Machine-readable record:** `docs/assurance/pi-driver-wiring-mutation-receipt.json`.

**Regenerated 2026-12-24 for #770, #890 and #891.** The Pi driver now compares the runtime and
every `SKILL.md` with the pin at each epoch, and refuses an output that holds a provider secret.
All four registered mutants were killed again at `28e214a`, by the registered detectors, and every
clean baseline passed first. The new refusals have their own tests, not registered mutants.

**Regenerated 2026-12-24 for #966.** The Pi driver now commits each launch before the epoch starts and settles how it ended.
All four registered mutants were killed again at `fa7d841`, by the registered detectors, and every
clean baseline passed first.

**Generation, 2026-12-23 (UTC).** `run_paired_evaluation` now checks the
evidence store before the first epoch: an audited store that has not registered this build's metric version is refused before spend. That changed the runner digest; the
launcher digest is unchanged. At commit `14e4b7f`, the generator reran the four
driver mutants and the same named tests killed all four. The new refusal is covered by
`test_split_oracle_executability.py::test_pi_lane_refuses_an_audited_store_at_another_metric_version_before_spend`,
not by a registered mutant.

**Generation, 2026-12-16 (UTC), #952.** The launcher now maps an
oracle timeout (`subprocess.TimeoutExpired`) to `PiLaunchError`, so the
launcher digest moved; the runner digest is unchanged from #944. At commit
`8121fa9`, the generator reran the four driver mutants and the same named
tests killed all four. The timeout refusal is covered by
`test_subject_pi_runner.py::test_oracle_timeout_refuses_before_evidence`,
not by a registered mutant.

**Generation, 2026-12-15 (UTC), #944.** `validate_pre_spend` now
refuses a split-oracle `scorer_name` before its other checks, which changed
the runner digest. At commit `a642112`, the generator reran the four driver
mutants and the same named tests killed all four. The new refusal has its
own mutants, M-S9 and M-S10, in
`split-oracle-executability-mutation-receipt.md`.

**Generation, 2026-12-15 (UTC).** At commit `9d31498`, the generator
reran the four existing driver mutants on the current main integration.
All four were killed by their named tests. The driver source digest did
not change. Terminal-status behavior has separate local fixture tests.

**Generation, 2026-12-12 (UTC).** The runner now refuses a non-success
runtime status even when Pi exits with code zero (#889). At commit
`a6fa125`, the generator reran all four existing wiring mutants. The clean
selections passed, and the same named tests killed all four mutants. This
run covers those existing obligations. Separate FakePi tests exercise the
new refusal. No live Pi run was made. The JSON omits the
host-specific scratch root in its recorded module paths.

**Current content pins:** `src/skill_harness/subject/pi/runner.py` at
`sha256:03758b484808577b55a89809756ca842c434a3de7d08becd42ea21b4ac54b1e7` and
`src/skill_harness/subject/pi/launcher.py` at
`sha256:3e9a3fbc825ed1cea7283d18b424bb43699853b5c9112fd77ce8bbfa70484c43`.
`tests/test_mutation_receipt.py` checks these digests, not the generation commit.

**Fourth generation, 2026-10-15.** `67c324e` removed the `validated` keyword
from `run_paired_evaluation`, so the driver always runs its pre-spend checks
on the spec it executes. That edit changed the runner digest from
`8fcda34f8f60` to `74e9fefc2ac5`. The receipt was regenerated from the clean
committed tree, and that digest equals the SHA-256 of the blob git stores.
All four cases are again KILLED by the same nodes. The JSON now carries the
generator's current ids, `M-R6` and `M-R7`. This document and the receipts
index keep the original ids `M-R1` and `M-R2` for the same two mutants (the
#536 rename note in `docs/receipts-index.md`).

**A superseded generation attested a digest no other machine could
reproduce.** The second generation pinned the runner at `d9d583a16539`, which
is the SHA-256 of the working file as it then sat on a Windows checkout, with
CRLF line endings. `.gitattributes` declares `*.py text eol=lf`, so git stores
and checks out that file with LF, and its committed bytes hash to
`8fcda34f8f60`. The content was identical either way; only the line endings
differed. The receipt therefore attested bytes that existed on one machine and
nowhere else, which is the opposite of what a content pin is for.

The local suite could not see it, because the local working file was the CRLF
one the receipt named. CI caught it on all four matrix cells at once, each
reporting `STALE_RECEIPT ... attested d9d583a16539, live 8fcda34f8f60`. The
generator hashes the working tree rather than the committed blob, so any
receipt generated from a CRLF working file will name an unreproducible digest;
that is a generator property, recorded here rather than repaired in this
change. First-generation pin: `b19793c`, superseded with the M-R1 correction
recorded below.

## Why this receipt exists

The driver commit said "five hand mutations confirm they bind to the wiring."
Those mutations ran in a scratch tree, were restored afterwards, and were
attested by nothing durable: a reader could not verify a single one. That is
exactly the shape of claim the #341 standard exists to retire. This receipt
converts the four receiptable cases to the standard's form.

The distinction the receipt attests: the adapter's controls were unit-tested
as HELPERS before the driver existed, and helpers nobody calls are dead code
with a docstring. Each case below mutates the DRIVER'S CALL, or the one
helper mechanism (the container version probe) that is only meaningful
through the call. The helpers' own predicates are attested separately by
`pi-adapter-refusal-mutation-receipt.md`; the two receipts are disjoint.

## Results

| mutant | obligation | mutation | verdict | killing tests |
|---|---|---|---|---|
| M-R1 | mr-driver-identity-gate | replace the driver's gate call with its measure-only form `verify_parser_identity(None)` — the declared identity is never compared, so an undeclared evidence pipeline passes the pre-spend gate and reaches spend | **KILLED** | `test_subject_pi_runner.py::test_parser_identity_mismatch_blocks_spend` (fails with DID NOT RAISE `ParserIdentityMismatchError` — the right assertion; the valid-path test passes under the mutant, as it must) |
| M-R2 | mr-driver-nonzero-epoch | drop the nonzero-returncode refusal — a crashed epoch is parsed and ingested as if it had run | **KILLED** | `test_subject_pi_runner.py::test_nonzero_epoch_refuses_before_evidence` |
| M-R4 | mr-container-version-probe | stop wrapping the container prefix in `measure_pi_version` — the pin names the host binary's version while the epoch runs the container's copy | **KILLED** | `test_subject_pi_runner.py::test_runtime_version_is_measured_across_the_container_boundary`; `test_container_version_mismatch_refuses_before_any_epoch` |
| M-R5 | mr-driver-container-wiring | the driver stops passing its `container=` to the version probe — the helper stays correct and the measured version still names the host | **KILLED** | the same two container tests as M-R4 |

Four hand-chosen mutants. **No mutation score is reported** — four cases
cannot support one; each is a named obligation, not a sample.

**2026-09-14, issue #536:** `M-R1` and `M-R2` in `MUTANTS` collided with the
`M-R1` and `M-R2` registered under the `389-` obligation prefix in
`paired-gate2-mutation-receipt`. The `389-` pair was registered first and keeps
its ids. This receipt's mutants were renamed: `M-R1` → `M-R6`, `M-R2` → `M-R7`.
`M-R3` is not reused: the section below already uses that id for the scratch
session's fifth case that was never registered. The table above still names the
original ids because it is a record of what the receipt measured; the new ids
are in `scripts/mutation_receipt.py` and in any receipt generated after this
change.

## What happened to M-R3

The scratch session's fifth case removed the driver's gate call entirely,
helper intact. Receipted form subsumes it: against the same two killing
tests, deleting the call and replacing the call with a bare measure are the
same obligation (the driver must COMPARE the declared identity, not merely
have a gate available). M-R1 covers it; M-R3 is not registered separately.

## How the mutants are shaped

M-R1's mutant is the helper's own documented apparatus-smoke posture:
`verify_parser_identity(None)` measures the live identity and compares
nothing. The name is already in runner.py's namespace, so the mutant
compiles, imports, runs, and reaches the spend boundary — the obligation it
attests is exercised, not merely crashed into.

**First-generation defect (2026-09-09, corrected same day):** the originally
registered M-R1 replaced the gate call with `parser_identity()`, a name that
was never imported in runner.py (the commit that claimed to add the import
only reflowed the import block; an import existing solely for the mutant
would have failed F401, which is likely why it silently did not land). That
mutant raised `NameError` at the call site, the registered tests went red
for the wrong reason, and the first-generation receipt attested a kill of an
obligation that was never exercised. The generator's import-check could not
catch it: the module imports fine; the failure is at call time. The
correction above was verified by hand before the mutant was re-registered:
the identity-mismatch test fails with DID NOT RAISE
`ParserIdentityMismatchError`, which is the assertion the obligation names.
The JSON was regenerated after the corrected mutant landed (`310466a`).

M-R4 and M-R5 pair deliberately: M-R4 mutates the helper and M-R5 mutates
only the argument at the driver's call site, so the pair attests that both
the mechanism AND the wiring to it matter, not one or the other.
