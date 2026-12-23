-- #966 — what the provider reported for a sampled response, and whether the
-- harness admitted it, recorded on the sample row itself.
--
-- A sample row is the harness's one record of a billed subject call that
-- returned a response: migration 0300 put the call's tokens and cost on it
-- (A41), and 1200 did the same for arm_samples. These four columns join them,
-- written by the same INSERT in the same evidence transaction:
--
--   requested_model  the model identifier the harness asked the provider for.
--   served_model     the identifier the provider's response reported, verbatim.
--                    NULL when the response reported none. It is the provider's
--                    own statement and is not independent proof of which model
--                    produced the output.
--   stop_reason      the stop reason the provider's response reported, verbatim.
--                    NULL when the response reported none.
--   admission        'admitted' when the response may contribute to a verdict,
--                    'refused' when it may not (another model served it, or its
--                    stop reason is absent or not one that ends a tool-free
--                    call). The cost columns are written either way.
--
-- Why on the row and not beside it: before this migration the refusal existed
-- only as an exception raised after the row had committed. A process that died
-- in between left a row a resume could not tell from an admitted one, and the
-- resumed run scored it (#968 review, check 7). One row, one transaction: the
-- response is never durable without its admission.
--
-- Existing rows: all four columns stay NULL. NULL admission means the facts were
-- not captured when the row was written; it is neither 'admitted' nor 'refused',
-- and nothing here or in the application fills it in later. subject_model is
-- unchanged and keeps its meaning (the requested identifier when the served one
-- names the same model, otherwise the served identifier or 'unknown').
--
-- Trigger coverage: the whole-row BEFORE UPDATE / BEFORE DELETE triggers on
-- samples (0001) and arm_samples (1200) already cover the new columns.

ALTER TABLE samples ADD COLUMN requested_model TEXT;
ALTER TABLE samples ADD COLUMN served_model TEXT;
ALTER TABLE samples ADD COLUMN stop_reason TEXT;
ALTER TABLE samples ADD COLUMN admission TEXT
    CHECK (admission IN ('admitted', 'refused'));

ALTER TABLE arm_samples ADD COLUMN requested_model TEXT;
ALTER TABLE arm_samples ADD COLUMN served_model TEXT;
ALTER TABLE arm_samples ADD COLUMN stop_reason TEXT;
ALTER TABLE arm_samples ADD COLUMN admission TEXT
    CHECK (admission IN ('admitted', 'refused'));
