-- #966 — every launched paired epoch, and what became of it.
--
-- A `samples` row needs a run, a score and an output, so it can exist only after
-- a paired evaluation has been parsed and ingested. An epoch whose capture does
-- not parse, or whose ingest crashes, was still launched and may still have been
-- billed; before this migration nothing in the store said so.
--
--   paired_attempts             one row per (study, arm, epoch), committed BEFORE
--                               the epoch is launched. `recorded_at_stage` is
--                               'launch' for that case and 'ingest' when a log
--                               arrived with no launch record, so a late record
--                               is never mistaken for an early one.
--   paired_attempt_settlements  at most one row per attempt: how the epoch ended,
--                               what it cost, and the three answers the registered
--                               rule needs, kept apart: the task outcome, why it
--                               could not be measured, and the model identity.
--
-- An attempt with no settlement was launched and its ending is unknown. That is
-- the state a crash leaves, and the state recovery looks for.
--
-- `apparatus_sha256` identifies the pin, parser, skill, prompt and oracle a Pi epoch
-- was launched with, so recovery cannot write it as evidence for another setup.
-- NULL in the Inspect lane, where Skill Harness does not launch the epoch.
--
-- `usd` and the token columns are NULL when no cost was reported. NULL is not zero.
-- `served_models_json` lists what each response reported, in order, with null for
-- a response that reported none. It is the provider's statement, not proof.
--
-- These rows are not a second home for the facts migration 1400 put on `samples`:
-- the sample row stays the record of a response that was ingested, and nothing
-- reads a verdict from here. Nothing is backfilled for runs ingested earlier.

CREATE TABLE paired_attempts (
    attempt_id TEXT PRIMARY KEY,
    study_id TEXT NOT NULL,
    lane TEXT NOT NULL CHECK (lane IN ('pi', 'inspect')),
    skill_name TEXT NOT NULL,
    condition TEXT NOT NULL CHECK (condition IN ('full', 'null')),
    epoch INTEGER NOT NULL CHECK (epoch >= 0),
    planned_pairs INTEGER NOT NULL CHECK (planned_pairs > 0),
    requested_model TEXT NOT NULL,
    rule_json TEXT NOT NULL,
    apparatus_sha256 TEXT,
    recorded_at_stage TEXT NOT NULL CHECK (recorded_at_stage IN ('launch', 'ingest')),
    recorded_at TEXT NOT NULL,
    UNIQUE (study_id, condition, epoch)
);
CREATE TRIGGER paired_attempts_no_update
    BEFORE UPDATE ON paired_attempts
    BEGIN SELECT RAISE(ABORT, 'append_only_violation: paired_attempts'); END;
CREATE TRIGGER paired_attempts_no_delete
    BEFORE DELETE ON paired_attempts
    BEGIN SELECT RAISE(ABORT, 'append_only_violation: paired_attempts'); END;

CREATE TABLE paired_attempt_settlements (
    attempt_id TEXT PRIMARY KEY REFERENCES paired_attempts(attempt_id),
    settled_by TEXT NOT NULL CHECK (settled_by IN ('run', 'recovery')),
    settled_at TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('valid', 'unmeasurable')),
    unmeasurable_reason TEXT,
    detail TEXT,
    model_identity TEXT NOT NULL
        CHECK (model_identity IN ('verified', 'registered_fallback', 'mismatch', 'not_reported')),
    eligible INTEGER NOT NULL CHECK (eligible IN (0, 1)),
    score REAL,
    termination TEXT,
    stop_reason TEXT,
    served_models_json TEXT NOT NULL,
    input_tokens INTEGER,
    cache_read_input_tokens INTEGER,
    cache_creation_input_tokens INTEGER,
    output_tokens INTEGER,
    usd REAL,
    CHECK (
        (outcome = 'valid' AND unmeasurable_reason IS NULL
         AND score IS NOT NULL AND termination IS NOT NULL)
        OR (outcome = 'unmeasurable' AND unmeasurable_reason IS NOT NULL)
    ),
    CHECK (
        eligible = 0
        OR (outcome = 'valid' AND model_identity IN ('verified', 'registered_fallback'))
    )
);
CREATE TRIGGER paired_attempt_settlements_no_update
    BEFORE UPDATE ON paired_attempt_settlements
    BEGIN SELECT RAISE(ABORT, 'append_only_violation: paired_attempt_settlements'); END;
CREATE TRIGGER paired_attempt_settlements_no_delete
    BEFORE DELETE ON paired_attempt_settlements
    BEGIN SELECT RAISE(ABORT, 'append_only_violation: paired_attempt_settlements'); END;
