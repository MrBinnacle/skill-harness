# Disposition: host account paths in frozen mutation receipts (#945)

**Date:** 2026-12-15. **Ruling:** maintainer, 2026-12-15, on #945: correct the
receipts forward, keep each receipt's evidence identity, and do not rewrite Git
history. **Base commit:** `14bb041`. The original bytes of every file named
below stay readable there and in all earlier history.

## What happened

Mutation receipts generated with 0.3.0 and 0.4.0 stored `module.__file__` as the
host printed it. On Windows that path sits in the temporary directory under the
user profile, so it names the account that ran the campaign. On `main` at
`14bb041`, 158 values in 17 receipts carried such a path. #942 fixed
`scripts/mutation_receipt.py` for new receipts inside the worktree.
`scripts/ebmom_mutation_receipt.py` still wrote the raw path, and both generators
still wrote host paths on the `INVALID_ISOLATION` branch.

Two prose lines also named the account: the refusal paragraph of
`stage1a-regime-708-mutation-receipt.md` and its entry in
`docs/receipts-index.md`. Five scripts under `scripts/screens/419/` hard-coded a
fixture directory under the profile.

## What changed in the receipts

Only `cases[].clean.module_file` and `cases[].mutant.module_file` changed. Each
value keeps the mutant directory and the path inside it, and the host's
temporary root becomes the placeholder `scripts/mutation_receipt.py` writes since #942:

    before: <the account's temporary directory>\mutation-receipt-<random>\M-S2-1\scripts\screens\419\simulate_stage1a_regime_685_stage2.py
    after:  <temporary worktree root>/M-S2-1/scripts/screens/419/simulate_stage1a_regime_685_stage2.py

These fields carry no verdict. The generator decided isolation from the
absolute path at generation time, and every changed value lay inside its own
mutant's worktree. The verdicts, killing assertions, `worktree_head`,
`source_digest`, `target_digests`, `production_tree_digest_*` and
`commit_under_test` are unchanged.

No content digest covers `module_file`. The receipts' digests are over the
source files they mutated, and no tracked file pins the bytes of a receipt
(searched for each receipt's SHA-256 and Git blob id before the edit). The
correction is therefore an in-place edit of the path fields, not a superseding
receipt. #945 names a superseding receipt as the form to use if a digest had
covered the field.

The edit is a text substitution on the raw bytes, so key order, indentation and
line count are unchanged. For every receipt the correction script loaded the
JSON before and after and asserted that the set of changed leaves is exactly the
`module_file` leaves it substituted, and that each new value equals the
placeholder plus the path below the old temporary root.

| receipt | values changed | SHA-256 before | SHA-256 after |
|---|---|---|---|
| `confounded-status-mutation-receipt.json` | 6 | `f834c3b92c3cb26f` | `82f0f74430a40ade` |
| `ebmom-gate-mutation-receipt.json` | 14 | `4bb72a151541f5ce` | `962df64e4c187bff` |
| `ebmom-v2-class2-mutation-receipt.json` | 2 | `490da790e9bc94a0` | `05d84dd8b3d90b17` |
| `ebmom-v2-form-b-mutation-receipt.json` | 2 | `4264afe2be64c552` | `5ddfbc569f521aea` |
| `ebmom-v2-one-per-world-mutation-receipt.json` | 2 | `982c8bf48bd6b8a5` | `b78ac0655634cca0` |
| `ebmom-v2-per-path-split-mutation-receipt.json` | 2 | `4543c8b16b52f8cf` | `40def240a1dc6423` |
| `hazard-entry-segmentation-mutation-receipt.json` | 6 | `c22fe5512ec00873` | `b7466bb6a9b51cba` |
| `path-c-tie-encoding-mutation-receipt.json` | 8 | `f4def31371bf5422` | `250756f36212b5c1` |
| `pi-driver-wiring-mutation-receipt.json` | 8 | `bdb748f904598522` | `e062aa8d67537b19` |
| `stage1a-regime-685-mutation-receipt.json` | 24 | `805936dde1632ec1` | `068d685a16bfb166` |
| `stage1a-regime-708-mutation-receipt.json` | 10 | `171f7e2507a243e9` | `f4cc46775d374f50` |
| `stage1a-regime-712-mutation-receipt.json` | 8 | `a12bbf794387b4b2` | `acc38e57af751253` |
| `stage1a-regime-715-mutation-receipt.json` | 6 | `e71d7ad209673959` | `9caba5cc69e2590d` |
| `stage1a-regime-718-mutation-receipt.json` | 32 | `a8f23fed27188e07` | `413a1bafeec33d04` |
| `stage2-pn-bound-798-mutation-receipt.json` | 2 | `c102e274beb4b78b` | `520353eb4706183b` |
| `stage2-starting-wealth-868-mutation-receipt.json` | 18 | `2efbff0f71a7d232` | `3a7539dc71e0c531` |
| `stage2-sweeps-720-mutation-receipt.json` | 8 | `92195de7029a4dea` | `4a1e445d29e9214b` |

Each digest is truncated to 16 hex characters.

## What did not change

`anchor-pin-mutation-receipt.json` keeps its two `/tmp/mutation-receipt-...`
values. They name a temporary directory, not a user profile.

No receipt was regenerated, and no finding, verdict or claim moved. The
currency gate in `tests/test_mutation_receipt.py` passes unchanged, because
it reads `target_digests`.

Git history is not rewritten. The original values remain in earlier commits,
and in any source distribution built from them. This disposition does not
claim to remove them from either.

## Prose and scripts

- `stage1a-regime-708-mutation-receipt.md` and its `docs/receipts-index.md`
  entry now name the #696 output directory as `<home>/wt-696-out/full`. The
  sentence still refuses the same claim.
- `cue_audit.py`, `screen_419.py`, `screen_419_opus.py`, `v4_cells.py` and
  `v4_identifiability_gate.py` resolve the fixture directory from the
  repository root. On the host that ran them it is the same directory.

## Recurrence

- `recorded_path` in `scripts/mutation_receipt.py` replaces the temporary
  worktree root, then the repository root, then the home directory with a
  placeholder. Both generators use it at both call sites and in the
  `INVALID_ISOLATION` note. The isolation check still reads the absolute path.
- `tests/test_tracked_host_paths.py` fails when any tracked JSON or Markdown
  file under `docs/`, or any tracked Python file under `src/` or `scripts/`,
  contains a user-profile path. It reports file and line only.
- `tests/test_mutation_receipt.py` and `tests/test_ebmom_mutation_receipt.py`
  drive `run_case` with fake subprocesses. They fail when a call site stores a
  host root, and they fail when a run that escaped its worktree stops being
  `INVALID_ISOLATION` or, for `scripts/mutation_receipt.py`, stops exiting
  non-zero.

## Next action

None for these receipts. A future receipt generator should store paths through
`recorded_path`; the tracked-file scan catches one that does not.
