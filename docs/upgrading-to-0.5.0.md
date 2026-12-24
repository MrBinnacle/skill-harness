# Upgrading from 0.4.0 to 0.5.0

If you only use `skill audit`, upgrade and stop there. It reads no database.

```bash
pip install --upgrade skill-harness
skill-harness --version
```

The rest applies if you keep an `evidence.db`, call `skill init` from a script, or run paired
comparisons.

## 1. Copy your databases first

The first 0.5.0 command that opens `evidence.db` for writing adds columns and tables to it. There
is no command that takes them out again. Stop any run in progress and copy `evidence.db`,
`runtime.db` and any `-wal` and `-shm` files beside them. Existing rows are not rescored or
backfilled: a fact that 0.4.0 did not record stays empty.

## 2. Add `--call-model` to scripts that run `skill init`

Extracting clauses is a paid model call. In 0.4.0, `skill init PATH` made it with no flag. In 0.5.0
it is made only when you ask for it.

| You want | 0.4.0 | 0.5.0 |
| --- | --- | --- |
| see what would be sent, no call | not available | `skill init PATH` |
| call the model, print the clauses | `skill init PATH` | `skill init PATH --call-model` |
| call the model, save the clauses | `skill init PATH --execute` | `skill init PATH --call-model --execute` |

`--execute` without `--call-model` exits 2. It makes no call and creates no database.

## 3. Register the new metric version in an audited store

This applies only if you ran `audit-metric` on the store. The outcome metric moves from version
0.5.0 to 0.5.4, and an audited store refuses a paired run or ingest under a version it has not
registered. Run this once for each metric you audited, before the next paired run:

```bash
skill-harness audit-metric subject:command_succeeds \
  --attest "why you accept this build" --execute --evidence-db evidence.db
```

The other metric this command accepts is `subject:file_contains`. Without `--execute` the command
shows what it would register and writes nothing. If you skip this step, `run pi-paired`
refuses before its first epoch and prints the command to use. An Inspect log you ingest yourself is
refused at ingest, after that run has already spent, so do this first. The 0.5.0 row stays beside the new one.

## 4. Say which paired runs count, before they launch

`run pi-paired` now refuses a config with no `eligibility` object, dry-run included, and a sized
run refuses a ratification record with no `eligibility` block. Add this to the run config, with
your own model:

```json
{
  "eligibility": {
    "comparison": "fixed-model",
    "served_model": "<the model that must answer>",
    "accepted_stop_reasons": ["stop", "max_tokens"],
    "missing_stop_reason": "exclude"
  }
}
```

- `fixed-model` allows no fallback. To compare a setup that may fall back to another model, register
  `routing-policy` and name the models in `fallback_models`. That is a different comparison.
- An epoch whose model was not reported, or was a different one, does not count.
- A run cut off at the token limit counts if you accept `max_tokens`, because running out of budget
  can be an effect of the skill.
- A pair counts only when both of its epochs do. An excluded pair is reported and not replaced.

If your config sets `declared_parser_identity`, the value written for 0.4.0 no longer matches and
the run is refused before it spends. Once you accept the new parser, print its identity and put
that object in the config:

```bash
python -c "import json; from skill_harness.subject.pi import parser_identity; print(json.dumps(parser_identity(), indent=2))"
```

A signed ratification record gains the block by dated amendment, not by editing. The
[ratification README](ratifications/README.md) lists every field.

`run evaluate-paired` now prints what was excluded in each arm. If the excluded pairs could have
changed the decision, it exits 2 with `EXCLUSIONS_COULD_DECIDE` and gives no verdict.

## 5. If a paired run stops part-way

Each launched epoch is now recorded before it starts. List them with:

```bash
skill-harness run paired-attempts --evidence-db evidence.db
```

Once the run has stopped, `skill-harness run pi-paired CONFIG --recover`, with the same database
paths as the run, closes the epochs it left open. It launches nothing. Runs ingested by 0.4.0 are
not listed.

## What else may refuse

These are the main ones. The [changelog](../CHANGELOG.md) has them all.

- `skill init` refuses an extraction whose reply stopped early.
- `run ablation` ends the run as failed when another model answers.
- `run ablation --execute` refuses a subject model with no price in the package's price table.
- `run ablation --resume` refuses a run that has finished, a run with no frozen budget, and a
  `--max-usd` above the cap that run froze. It runs the plan the run froze.
- In Python, `preflight_sized_run` now requires the run's `oracle`.
- `subject.validate_oracle.validate_discrimination_cases` is removed. Call
  `validate_oracle_command` with the expected exit code.

## What 0.5.0 does not fix

`run pi-paired --execute` has no spend cap and no ledger
([#950](https://github.com/MrBinnacle/skill-harness/issues/950)). `run ablation` can record too
little spend after a crash or a budget stop
([#917](https://github.com/MrBinnacle/skill-harness/issues/917),
[#918](https://github.com/MrBinnacle/skill-harness/issues/918)). Set a limit with your model
provider as well.
