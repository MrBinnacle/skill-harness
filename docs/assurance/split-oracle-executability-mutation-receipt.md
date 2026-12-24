# Mutation receipt: split-oracle executability (#611, #944)

**Standard:** #341. **Repairs:** #944 (item B3 on #611) and items B1 and B2 on #611.
**Generator:** `scripts/mutation_receipt.py --select 611`. **Machine-readable record:**
`docs/assurance/split-oracle-executability-mutation-receipt.json`.
**Pinned by content, not by commit:**
`src/skill_harness/subject/ingest.py` at
`sha256:dfcc4e0774160680c66ca119df8a02635ad22631c912abc475dd6a5e6438d013`,
`src/skill_harness/subject/inspect_adapter.py` at
`sha256:c5c3209993f52cb2bc983da938fb76c3934e711a966a04e107fe63cca2c5c143`, and
`src/skill_harness/subject/paired_launch.py` at
`sha256:8538f6a799892d55ec3f8ca0efce6c9187e8730daff750475d7a1dab2c20db2c`, and
`src/skill_harness/subject/pi/runner.py` at
`sha256:7131f7789f725e6e115cebc2531d9cceeb6d381ebb7e27415073501ee8f98d5f`.
**Commit at generation:** `a58df45` - informational only. Currency is checked against the
digests above by `tests/test_mutation_receipt.py`. **Python:** 3.13.18.

**Regenerated 2026-12-24 for #770, #890 and #891.** The Pi driver now compares the runtime and
every `SKILL.md` with the pin at each epoch, and refuses an output that holds a provider secret. The skill copy no longer takes its path from the frontmatter name (#888).
All ten registered mutants were killed again at `a58df45`, by the registered detectors, and every
clean baseline passed first. The new refusals have their own tests, not registered mutants.

**Regenerated 2026-12-24 for #966.** Ingest, preflight and the Pi driver gained the registered eligibility rule. M-S1's anchor follows the reworded line.
All ten registered mutants were killed again at `fa7d841`, by the registered detectors, and every
clean baseline passed first.

**Regenerated 2026-12-23, second time.** The Pi driver and preflight each gained a check: an audited store that has not registered this build's metric version is refused before spend.
The `paired_launch.py` and `pi/runner.py` digests moved; `ingest.py` did not. All ten mutants were
killed again at `14e4b7f` and every clean baseline passed first.

**Regenerated 2026-12-23 for #966.** Paired ingest now reads the model and stop reason each
sample's output reported (oracle identity 0.5.3; the earlier `ingest.py` digest was
`sha256:35fac8eb666d4e69808274bc5524069daaafac52a1d66a26f712677e84d6ae04`). All ten mutants were
killed again and every clean baseline passed first.

Each case runs in its own git worktree at a fixed commit, with `PYTHONPATH` pinned to that
worktree's sources. Per case the generator asserts that the clean baseline passes first with a
nonzero collection, that the imported `module.__file__` resolves inside the worktree, that the
mutant differs from the clean source and imports, and that the production tree is byte-unchanged
afterwards.

## What the repairs are

- **B3 (#944).** `write_paired_evidence` refuses an epoch named `invariant_oracle` or
  `completion_oracle` that lacks either split score. The Pi lane builds samples without
  `parse_eval_log`, so before this check it wrote a one-score verdict under the split name.
- **B1.** `build_paired_tasks(oracle="invariant_oracle", completion_arg=...)` attaches both
  registered scorers. `completion_arg` is required with the split oracle, refused without it, and
  checked for NUL bytes.
- **Pi pre-spend gate (#944).** `validate_pre_spend` in `subject/pi/runner.py` refuses a spec
  whose `scorer_name` is `invariant_oracle` or `completion_oracle` with
  `SplitOracleUnsupportedError`, before the parser check and the runtime probe. A Pi spec carries
  one oracle command, so the run could never produce both split scores. Before this check it spent
  every epoch and every oracle call, and only the B3 write-path check refused it.
- **B2.** `preflight_sized_run` takes the run's oracle. It refuses, before the API key is read, a
  record whose `outcome_type: invariant` does not match the split oracle, and an invariant record
  without `hazard_action` and `hazard_floor`.

## Results

| mutant | obligation | mutation | verdict | killing test |
|---|---|---|---|---|
| M-S1 | write-split-check | remove the write-path split check | **KILLED** | all four rows of `test_subject_ingest.py::test_write_refuses_split_name_without_both_split_scores` |
| M-S2 | write-split-check | require only the invariant score | **KILLED** | `test_write_refuses_split_name_without_both_split_scores[invariant_oracle-1.0-None]` |
| M-S8 | write-split-check | check only the Null arm | **KILLED** | `test_subject_ingest.py::test_write_refuses_split_name_when_the_full_arm_lacks_a_score` |
| M-S3 | split-producer | attach only the invariant scorer in split mode | **KILLED** | `test_subject_layer.py::test_split_producer_ingests_both_scores` |
| M-S4 | split-producer | drop the `completion_arg` binding | **KILLED** | both rows of `test_subject_layer.py::test_build_paired_tasks_binds_completion_arg_to_split_mode` |
| M-S5 | split-producer | drop `completion_arg` from the NUL-byte check | **KILLED** | `test_subject_layer.py::test_build_paired_tasks_refuses_nul_byte_in_completion_arg` |
| M-S6 | preflight-binding | remove the `outcome_type` / split-oracle binding | **KILLED** | both rows of `test_paired_launch.py::TestOracleBinding::test_split_outcome_mismatch_refuses_before_the_key` |
| M-S7 | preflight-binding | remove the hazard-field refusal | **KILLED** | `test_paired_launch.py::TestOracleBinding::test_invariant_record_without_hazard_fields_refuses` |
| M-S9 | pi-pre-spend-split | remove the Pi pre-spend split-oracle refusal | **KILLED** | both rows of `test_split_oracle_executability.py::test_pi_lane_refuses_split_oracle_before_spend`, on the typed-refusal assertion: `PairedLogMismatchError` escapes from the write path after the epochs ran |
| M-S10 | pi-pre-spend-split | run the runtime probe before the Pi refusal | **KILLED** | both rows of the same test, on `fake.version_probes == []` |

Ten hand-chosen mutants, one per added clause or clause branch. **No mutation score is reported.**

## Declared equivalent mutant

Dropping `record.hazard_floor` from the M-S7 clause leaves `None in (record.hazard_action,)`.
That mutant is equivalent and was not run: `parse_rat_record` refuses a record that carries one
hazard field without the other, so no parsed record reaches preflight with only one of them.

## Refuses to claim

- That a split-oracle run has been executed against a real model. The B1 test uses `mockllm`,
  Inspect's `local` sandbox and a solver that only places the skill description in the Full
  transcript.
- That CI runs the B1 producer test. CI installs `.[dev]` without the `[inspect]` extra, so
  `test_split_producer_ingests_both_scores` skips there. M-S3 was killed on a host with the extra.
- Anything about the Gate-2 read on a split run. No test here runs `paired_gate2_read`.

**Regenerated 2026-12-23, third time.** Only a docstring in `paired_launch.py` changed; `pi/runner.py` and `ingest.py` did not move. All ten mutants were killed again at `72b7ee6` and every clean baseline passed first.
