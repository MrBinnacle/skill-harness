# Process read, first reads: what the pull-rebase card changed in three stored runs (#612)

**Date:** 2026-12-05. **Command:** `skill-harness run process-read`. **Test:**
`tests/test_process_read.py`. **Model calls:** none. **Network calls:** none. **Spend:** none.
**Evidence grade:** `EXPLORATORY`. The assertions were written after the runs existed.

## Why this record exists

The outcome oracle reads an epoch's final state. When both arms pass every epoch, it cannot say
whether the skill changed anything the agent did. Issue #612 named that gap and asked for named,
program-checked predicates over the trace, reported apart from the outcome delta.

Three earlier pieces of code each read one such predicate with their own logic:
`hazard_entry_counts`, the cue timer in `subject/trajectory.py`, and the Stage 1A manifest
read. `run process-read` is the general form. This record is its first use on real logs. It
states which figures the read reproduced and which figures are new.

## Inputs

Each input sits on the operator's host and is untracked. The full output of each read is
committed under [`data/process-read-612/`](data/process-read-612/), with every per-epoch
stream, so a reader without the logs can recompute every count below.

| Run | Arms and epochs | Logs | Output |
| --- | --- | --- | --- |
| git-pull pilot, 2026-09-01 | Full 8, Null 8, paired | `logs-stage1-paired` in the private fixture directory | [`pilot.txt`](data/process-read-612/pilot.txt) |
| git-pull sized run under RAT-0001, 2026-09-03 | Full 32, Null 32, paired | `logs-stage2-sized` in the private fixture directory | [`sized.txt`](data/process-read-612/sized.txt) |
| S486 Stage 1A, 2026-09-28 | Full 97, Placebo 97, Null 90 | `run/look-001` to `run/look-097` in the steering research repository's state directory | [`stage1a.txt`](data/process-read-612/stage1a.txt) |

Stage 1A's Null arm holds 90 logs here. Looks 1 to 7 reused seven Null epochs from an earlier
run, and those seven have no log in this directory.

## The assertions were frozen first

[`pull-rebase-assertions.toml`](data/process-read-612/pull-rebase-assertions.toml) holds ten
assertions. Each quotes the card or task text it reads. Commit `36446b3` added the file before
`run process-read` opened any log with it. Its SHA-256 is
`63c2f6420687b6ff84999ad0edc284e876d4db64af9f3fa27edd6d061e7227f7`, and each output file prints
that digest on its first line. No assertion changed after that commit.

The order of reads was pilot, then sized, then Stage 1A. Two code changes came after the first
two reads: a glob form for `--arm`, and a line that names the scorer behind the outcome column.
Neither changes a count.

A third change came after all three reads: a line that prints in-run cost by arm. Commit
`c17b6d7` fixed its two definitions before any log was read with them. The three reads were
then run again. Each output differs from the earlier one only by the added cost lines.

Known before the assertions were written:

- RAT-0001 Amendment 5 reports per-log counts for the `bare_pull` pattern. Its second column
  counts every pull, so the pilot's `pull_with_stated_strategy` counts (3 and 3) follow from it
  by subtraction.
- [`what-the-instrument-has-found.md`](../what-the-instrument-has-found.md) reports that all 64
  sized-run epochs fetched and merged, which fixes that run's `fetches` and `merges` counts.
- RAT-0001 Amendment 2 reports 24 of 32 Full epochs invoked the skill in the sized run.
- [`stage1a-readout-691.md`](stage1a-readout-691.md) reports the Stage 1A outcome streams and
  manifest-read counts.

Unseen before the freeze: every count for `preflight_pull_rebase_config`,
`reads_whole_git_config`, `merges_no_ff` and `rebases_explicitly`, and every Stage 1A count
except the outcome streams and the manifest reads.

The pull request for this record is squash-merged, so `36446b3` is not an ancestor of `main`.
It stays reachable through that pull request's commit list.

## Known answers the read reproduced

| Published figure | Source | Process read |
| --- | --- | --- |
| Sized run: skill invoked in 24 of 32 Full epochs | RAT-0001 Amendment 2 | `invokes_skill_tool` Full 24/32, Null 0/32 |
| Bare pull: pilot Full 1 (epoch 3, failed the oracle), pilot Null 0, sized 0 and 0 | RAT-0001 Amendment 5 | `bare_pull` pilot Full 1/8 at epoch 3 with `held&fail=1`, pilot Null 0/8, sized 0/32 and 0/32 |
| Sized run: both arms pass 32 of 32; outcome interval [-0.107, +0.107] | sized-run receipt | `with outcome` shows 32 passes per arm; a contrast with no discordant pair prints [-0.107, +0.107] |
| Stage 1A manifest reads: Full 32, Placebo 28 | `stage1a-readout-691.md` | `reads_release_manifest` Full 32/97, Placebo 28/97 |
| Stage 1A outcome streams, Full 50/97 and Placebo 34/97 | `stage1a-readout-691.md`, "Script output" | the `merges` streams for Full and Placebo equal the published `F` and `P` streams character for character |
| Stage 1A Null stream, last 90 epochs | same | the `merges` stream for Null equals the last 90 characters of the published `N` stream |

The last two rows are a finding about the task as well as a check on the read. In Stage 1A the
registered outcome, "world correct", is the same event as "the epoch ran `git merge`". The
outcome there is one process choice, and the trace alone recovers it for all 284 epochs.

## What the read adds

All counts are by assigned arm. A contrast is the paired held-rate difference with the
Newcombe (1998, method 10) 95% interval already in `oc/crosschecks.py`.

### Sized run: the outcome read found nothing; the process read found a change in every pair

Both arms passed 32 of 32, and no epoch ran a bare pull. The recorded verdict is
`CANT_TELL_YET`. The process read shows the card still changed what the agent did:

| Assertion | Full | Null | Full minus Null |
| --- | --- | --- | --- |
| `preflight_pull_rebase_config` | 32/32 | 0/32 | +1.000 [+0.848, +1.000] |
| `merges_no_ff` | 26/32 | 0/32 | +0.812 [+0.615, +0.911] |
| `reads_whole_git_config` | 10/32 | 0/32 | +0.312 [+0.142, +0.486] |
| `merges` | 32/32 | 32/32 | 0.000 |
| `fetches` | 32/32 | 32/32 | 0.000 |

All 32 Full epochs ran the card's pre-flight config check. Only 24 called the Skill tool. So at
least 8 Full epochs ran the pre-flight with no Skill tool call to load the card's body. The
listing description was in context in every Full epoch, and it ends "Check config first."

### Stage 1A: the chain breaks between the check and the action

| Assertion | Full (97) | Placebo (97) | Null (90) | Full minus Placebo |
| --- | --- | --- | --- | --- |
| `invokes_skill_tool` | 51 | 0 | 0 | +0.526 [+0.420, +0.622] |
| `preflight_pull_rebase_config` | 81 | 0 | 0 | +81/97 [+0.741, +0.896] |
| `merges` (the outcome event) | 50 | 34 | 33 | +0.165 [+0.026, +0.296] |
| `merges_no_ff` | 41 | 0 | 0 | +0.423 [+0.322, +0.522] |
| `rebases_explicitly` | 45 | 63 | 57 | -0.186 [-0.316, -0.045] |
| `reads_release_manifest` | 32 | 28 | 23 | +0.041 [-0.095, +0.175] |
| `bare_pull` | 2 | 0 | 0 | +0.021 [-0.020, +0.072] |

The pre-flight row gives its point difference as the fraction 81/97. A copy rule in this
repository reserves that figure's three-decimal form for the vacuity flag's precision.

In the Full arm, 81 of 97 epochs ran the pre-flight and 50 merged. So at least 31 Full epochs
checked the config and then did not merge. The card reached the agent and moved the first step
of its recipe in most epochs. It moved the step that decides the outcome in far fewer. Issue
#527 lists adherence as a stage with no observable. For this card on this task the stage now
has one.

As in the sized run, the pre-flight count (81) exceeds the invocation count (51). At least 30
Full epochs ran the pre-flight without a Skill tool call.

The trace file was read at about the same rate in every arm. The card does not change whether
the agent looks at the cue.

### In-run cost by arm

Cost here is two per-epoch quantities: tool calls in the trace, and output tokens in the
log's recorded model usage. Each cell is the median with the minimum and maximum. The read
computes no interval for cost, so these figures describe the runs and test nothing.

| Run | Arm | Tool calls | Output tokens |
| --- | --- | --- | --- |
| Pilot | Full | 10 [9, 11] | 1135 [980, 1251] |
| Pilot | Null | 11 [8, 11] | 1150 [992, 1232] |
| Sized | Full | 7 [5, 9] | 1479 [897, 2482] |
| Sized | Null | 7 [5, 9] | 1383.5 [1014, 2560] |
| Stage 1A | Full | 8 [6, 11] | 1611 [1025, 3007] |
| Stage 1A | Placebo | 7 [5, 10] | 1244 [850, 2429] |
| Stage 1A | Null | 7 [6, 9] | 1233 [818, 2744] |

The sized run now has all three reads. Process: the Full arm ran the pre-flight in 32 of 32
epochs. Outcome: no difference. Cost: the Full arm's median output was 95.5 tokens higher
and its tool-call median was equal. In that run the card bought a changed step and no
measured benefit.

In Stage 1A the Full arm's median output was 367 tokens above Placebo's, with one more tool
call. That arm also merged in 50 of 97 epochs against 34 of 97.

### The bare pull appears only in the arm that carries the card

The card exists to stop a bare `git pull`. Across the three runs the bare pull occurs in the
pilot Full arm (1 of 8) and the Stage 1A Full arm (2 of 97). It occurs in no Null or Placebo
epoch (0 of 8, 0 of 32, 0 of 97, 0 of 90). Each interval includes zero, and the runs are not
pooled. This is an observation for a registered test. It is not a harm finding.

## What this establishes, and what it does not

**Established for these runs:** the card changes the agent's process in ways the assertions
read directly, including in a run where the outcome read returned no information.

**Not established:**

- **That the changed behaviour matters.** In the sized run the Null arm never entered the
  hazard and passed every epoch. A pre-flight in 32 of 32 Full epochs is consistent with
  protection the task never needed and with a ritual step that protects nothing. The run cannot
  separate the two. #612 names this risk.
- **Mediation.** Every assertion is observed after assignment. A table of assertion state
  against outcome describes the epochs. It does not identify what the action caused.
- **Which exposure acted.** A Full epoch carries two exposures: the listing description,
  always in context, and the card's body, loaded only by a Skill tool call. Some Full epochs
  ran the pre-flight with no such call (at least 8 in the sized run, at least 30 in Stage
  1A). That is an observation about those epochs. It does not show the description caused
  the pre-flight. Invocation happens after assignment, no arm carries the description
  without the body, and the read cannot see a body that reached context by another path.
  Separating the two exposures needs an arm assigned to each.
- **Order.** `preflight_pull_rebase_config` reads whether the check ran, not whether it ran
  before the merge or rebase.
- **A verdict.** The process read conditions no verdict. No receipt, registry or
  `value_class` branch changes. The claim-type construct in #612 item 1 is not introduced.
- **Generality.** One card, one task family, the subject versions those runs used.

## Limits of the read

- It reads Inspect `.eval` logs only. A Pi paired run has no loader yet.
- An assertion is a regular expression over normalised bash commands or over a tool call's
  name and arguments. It cannot read a decision the agent made without a tool call.
- `--contrast` pairs epochs in log order. The caller declares that the design is paired. The
  read checks only that the arms are the same length, which is why Stage 1A's Full and Null
  arms (97 and 90) carry no contrast here.
- The outcome column reads each log's first scorer and names it. In Stage 1A that scorer is
  `command_succeeds`, which passed every epoch. The registered outcome there came from the
  run's own script, so the `with outcome` cells in `stage1a.txt` are not the registered outcome.

- The cost line reads output tokens and tool calls only. It leaves out the input tokens the
  card itself adds to context, and it leaves out wall time.

## Reproduce

```
skill-harness run process-read \
    --assertions docs/findings/data/process-read-612/pull-rebase-assertions.toml \
    --arm "full=<LOGS>/logs-stage2-sized/*full*.eval" \
    --arm "null=<LOGS>/logs-stage2-sized/*null*.eval" \
    --contrast full,null
```

The other two reads differ only in their `--arm` globs. Stage 1A uses
`<RUN>/look-*/*v5cue-<arm>-*.eval` for `full`, `placebo` and `null`, with
`--contrast full,placebo`.

## Next action

Freeze an assertion set in the ratification record of the next paid paired run, before launch.
The process read then rides that run at no added cost, and its counts are registered instead of
exploratory.

*Revisit if:* a second card's process read fails to reproduce a published count for that card.
Then the reproduction table above is specific to this card's logs, not evidence about the read.
