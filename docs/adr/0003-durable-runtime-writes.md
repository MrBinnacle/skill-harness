# Runtime writes commit at synchronous = FULL

Status: accepted, 2026-12-15. Maintainer ruling on run accounting, recorded on
[#917](https://github.com/MrBinnacle/skill-harness/issues/917#issuecomment-7749949633):
financially consequential runtime transactions must survive a crash once committed. Supersedes
council decision A22 (`docs/PLAN.md`, phase 1.5a) for the runtime database.

## Context

A22 split the two stores. `evidence.db` opened at `PRAGMA synchronous = FULL` and `runtime.db`
at `NORMAL`, on the reasoning that runtime state could be re-derived from evidence after a crash.
That reasoning no longer holds. The runtime store keeps the cost ledger and run budgets today, and
the accounting work on #917 adds a reservation row written before each provider call. A
reservation exists precisely because no evidence row exists yet, so nothing can re-derive it.

SQLite documents the difference (<https://www.sqlite.org/pragma.html#pragma_synchronous>):

> WAL mode is always consistent with synchronous=NORMAL, but WAL mode does lose durability. A
> transaction committed in WAL mode with synchronous=NORMAL might roll back following a power loss
> or system crash. Transactions are durable across application crashes regardless of the
> synchronous setting or journal mode.

> With synchronous=FULL in WAL mode, an additional sync operation of the WAL file happens after
> each transaction commit. The extra WAL sync following each transaction helps ensure that
> transactions are durable across a power loss.

The same page's matrix rates WAL with FULL as "ACID" and WAL with NORMAL as "Maybe not durable".

## Decision

Every connection the harness opens commits at `synchronous = FULL`. `open_db` sets it
unconditionally and no longer takes a `synchronous` argument. `open_evidence`, `open_runtime`,
`open_evidence_readonly` and `StorageContext` all reach SQLite through `open_db`, and
`tests/test_structural_bans.py` refuses a raw `sqlite3.connect(` anywhere else in `src/` or
`tests/`. The journal mode stays WAL.

Two options were weighed.

- **A: FULL on every runtime connection.** Chosen.
- **B: FULL only on the financial write paths.** Declined because it cannot be enforced. The
  setting belongs to the connection, and SQLite refuses to change it inside a transaction.
  Measured on SQLite 3.50.4: `PRAGMA synchronous = FULL` after `BEGIN IMMEDIATE` raises
  `sqlite3.OperationalError: Safety level may not be changed inside a transaction`. Option B
  would therefore toggle the connection between transactions, and every non-financial path would
  have to restore NORMAL afterwards. A financial write that followed a missed or failed toggle
  would commit at NORMAL with no error. A second, FULL-only connection would avoid the toggle but
  add a writer to a store whose writer exclusion is `BEGIN IMMEDIATE` on one connection per
  process (A26). Option A makes the weaker setting unreachable from the sanctioned open path.

## What is guaranteed, and what is not

- **Process crash.** A committed runtime transaction survives the process dying at any setting;
  SQLite guarantees it. `tests/test_pragmas.py` demonstrates it for the harness: a subprocess
  commits three cost-ledger rows through `writer_transaction`, exits with `os._exit` and leaves
  a hot WAL. The test then reopens the store through `StorageContext`, finds all three rows and
  reads `synchronous = 2`.
- **Power loss or OS crash.** Not demonstrated, and claimed only as far as the platform
  guarantees it. With WAL and FULL, SQLite syncs the WAL at every commit (`FlushFileBuffers` on
  Windows), so a committed transaction survives power loss if the storage honours the flush.
  Whether a given disk's write cache honours it is not measured.

## Cost

Measured 2026-12-15 on the development machine (Windows 11, SQLite 3.50.4, the C: volume that
holds the stores). Each pair is two runtime transactions through the real path: `open_runtime`,
then a `writer_transaction` that inserts a `cost_ledger` row and one that updates `run_budget`
spend. That is the per-call shape the accounting work adds. 500 pairs per run, 5 runs per side,
alternating, with the row count asserted after each run. Two unrelated heavy jobs shared the
machine.

| setting | median per pair, per run | p95 range |
|---|---|---|
| NORMAL | 0.052 to 0.061 ms | 0.120 to 0.146 ms |
| FULL | 3.55 to 8.47 ms | 5.4 to 13.4 ms |

The limiter is the WAL flush at each commit, about 2 to 4 ms per commit on this disk. The FULL
medians fall into two groups (3.6 to 3.8 ms and 8.3 to 8.5 ms), which follow the disk load from
the other jobs. A provider call takes seconds, so the added cost is under 1% of a call's wall time.
That share is inferred; the provider latency was not measured here.

## Consequences

- A22 no longer governs runtime. `docs/PLAN.md` and `docs/PRD.md` keep their A22 text, marked as
  superseded by this record.
- Every test that writes the runtime store now pays the flush.
- Removing the `PRAGMA synchronous = FULL` line from `open_db` is not caught by a test on this
  build, because its compiled default is already FULL (2). The explicit line keeps the guarantee on
  a build whose default is NORMAL.

*Revisit if:* a measured runtime write path shows the flush is a material share of a run's wall
time, or a writer needs a connection that does not come from `open_db`.
