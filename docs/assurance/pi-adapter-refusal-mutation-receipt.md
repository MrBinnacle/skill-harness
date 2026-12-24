# Mutation receipt: the Pi adapter's own refusal predicates

**Standard:** #341. **Build:** the Pi paired subject lane
(`src/skill_harness/subject/pi/`), the thin adapter into the existing
`ParsedEvalLog` seam. **Generator:** `scripts/mutation_receipt.py --select pi-`.
**Machine-readable record:** `docs/assurance/pi-adapter-refusal-mutation-receipt.json`.
**Pinned by content, not by commit:** `src/skill_harness/subject/pi/launcher.py`
at `sha256:3e9a3fbc825ed1cea7283d18b424bb43699853b5c9112fd77ce8bbfa70484c43` and
`src/skill_harness/subject/pi/parser.py` at
`sha256:efebd515b2d48daaa7897f6e9a74af3cdda33b3b2d94c06b843baa3b884c61a5`.
**Commit at generation:** `28e214a` — informational only; currency is checked
against the digests above by `tests/test_mutation_receipt.py`.

**Regenerated 2026-12-24 for #770.** A version probe that times out or cannot start is now a `PiLaunchError`.
All three registered mutants were killed again at `28e214a`, by the registered detectors, and every
clean baseline passed first.

**Regenerated 2026-12-24 for #966.** The parser now reads the model each response reported and salvages the cost of an epoch it cannot parse.
All three registered mutants were killed again at `fa7d841`, by the registered detectors, and every
clean baseline passed first.

**Regenerated 2026-12-20 for #952 after rebase.** `run_oracle_command` now maps `subprocess.TimeoutExpired` to `PiLaunchError`, so an oracle timeout is a typed apparatus refusal before any evidence is assembled. All three registered refusal mutants were re-run against the combined tree (MRB-351 plus #952) and still fail their named tests. The timeout refusal is covered by the FakePi driver test, not by a registered mutant.

**Regenerated 2026-12-20.** The session and events readers now split JSONL on LF only, so a record holding a raw U+0085, U+2028 or U+2029 is no longer cut in two (MRB-351). Each of the three registered refusal mutants still fails its named test.

**Regenerated 2026-12-15.** The parser now refuses a terminal failure even when an earlier assistant turn stopped. Each of the three registered refusal mutants still fails its named test. Separate driver tests cover error and abort after a prior stop.

**Regenerated 2026-12-12.** The registered detectors still killed each named
mutant against the source at `6a1079b`. Every clean baseline passed first.
The JSON records module paths relative to the temporary worktree root.

**Regenerated 2026-09-09** after the driver-wiring arc (`b19793c`) moved
launcher.py (`dc4b7656254f` to `e2c59a26358834`): all three mutants re-run,
all three kills held by the same detectors. Earlier generation: `9dc7a4e`,
same digests, after the container-boundary fix.

Each case ran in its **own git worktree** at the recorded commit. Production was
never mutated in place; the generator asserts the production tree is
byte-unchanged afterwards, that the clean baseline passes first with nonzero
collection, that the mutant imports, and that the named test fails under it.

## What the predicates are

The adapter owns three refusals that fire BEFORE any model spend or any ingest.
They are apparatus validation; the scientific refusal predicates
(`UnexposedFullEpochError`, `NullArmContaminationError`) live downstream in
`subject/ingest.py` and are attested by the #387 receipt, not here.

- **Roster symmetry** (`verify_pair_symmetry`): the Full roster must equal the
  Null roster plus exactly the treatment entry. A baseline that differs across
  arms breaks the contrast before the first epoch launches.
- **Parser identity** (`verify_parser_identity`): the live parser/capture
  pipeline's version, content hash and AST semantic digest must equal the
  declared identity. An undeclared evidence pipeline must not spend.
- **Mid-epoch identity** (`_verify_identity`): a second `model_change` session
  entry means the subject changed mid-epoch. That is an apparatus error, not
  metadata; the epoch is refused before ingest.

## Results

| mutant | obligation | mutation | verdict | killing tests |
|---|---|---|---|---|
| M-P1 | pi-roster-symmetry | empty the cross-arm baseline check in `verify_pair_symmetry` | **KILLED** | `test_subject_pi.py::test_pair_symmetry_checks` |
| M-P2 | pi-parser-identity | skip the declared-vs-live comparison in `verify_parser_identity` | **KILLED** | `test_subject_pi.py::test_verify_parser_identity_refuses_mismatch` |
| M-P3 | pi-mid-epoch-identity | drop the second-`model_change` count guard in `_verify_identity` | **KILLED** | `test_subject_pi.py::test_parse_refuses_mid_epoch_model_change` |

Three hand-chosen mutants. **No mutation score is reported** — three cases
cannot support one; each case is a named obligation, not a sample.

## Why the mutants are shaped this way

Each mutant disables exactly one guard by replacing its condition with `False`,
leaving the exception class, message and call site in place so the mutant
compiles and imports and the only behaviour that changes is that the refusal
can no longer fire — the same shaping the #387 receipt used. M-P3's fixture is
deliberately discriminating: the synthetic second `model_change` entry carries
the SAME subject as the launch identity, so only the count guard can fire; a
subject-mismatch guard mutation would survive against it and falsely read as a
gap in the receipt.
