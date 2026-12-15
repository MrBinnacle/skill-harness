# Domain Docs

How the engineering skills should consume this repo's domain documentation when exploring the codebase.

## Before exploring, read these

- **`GLOSSARY.md`** at the repo root, or
- **`GLOSSARY-MAP.md`** at the repo root if it exists: it points at one `GLOSSARY.md` per context. Read each one relevant to the topic.
- **`docs/adr/`**: read ADRs that touch the area you're about to work in. In multi-context repos, also check `src/<context>/docs/adr/` for context-scoped decisions.

If any of these files don't exist, **proceed silently**. Don't flag their absence; don't suggest creating them upfront. The `/domain-modeling` skill (reached via `/grill-with-docs` and `/improve-codebase-architecture`) creates them lazily when terms or decisions actually get resolved.

## Scientific context for substantive work

The scientific question is the causal contribution of an agent intervention. Reusable
skills are the instrument's current subject. That broader question is not a claim that
the released instrument already supports every kind of intervention.

For changes to measurement, experiment design, adapters, or scientific interpretation,
recover the relevant prior work before designing a substitute:

- [The instrument's findings](../what-the-instrument-has-found.md) and
  [Stage 1A operating characteristics](../findings/stage1a-regime-operating-characteristics.md):
  a ceiling, an absent hazard, and an underpowered decision rule are different limits.
  Preserve the original registrations and results.
- [The gate-chain design](../design/gate-chain-instrument-S471.md) and
  [pre-spend qualification](https://github.com/MrBinnacle/skill-harness/issues/611):
  separate visibility, intervention opportunity, sensitivity, and measured effect.
- [Resolving experiments](https://github.com/MrBinnacle/skill-harness/issues/762):
  distinguish whole-task treatment effect, effect at eligible decisions, and
  mechanism behavior under a frozen action. A deterministic mechanism test
  does not establish how often an agent chooses the action.
- [Native evaluation comparison](https://github.com/MrBinnacle/skill-harness/issues/743):
  reuse existing native artifacts and execution capabilities where sufficient.
  Keep native execution separate from evidence normalization, admissibility,
  statistical interpretation, and reporting.
- [Process checks](https://github.com/MrBinnacle/skill-harness/issues/612),
  [capability isolation](https://github.com/MrBinnacle/skill-harness/issues/820),
  and [deployment value](https://github.com/MrBinnacle/skill-harness/issues/648):
  do not equate invocation with effect, unknown with absence, or a favorable
  result with realized value.

These are routes to dated evidence and live owning issues, not a second specification
or delivery queue. Consult current issue dispositions and the accepted ADRs, PRD,
invariants and source before changing behavior. Do not infer spend or release authority
from a research proposal. Routine fixes need only their relevant local context.
Private operator context, when available through authorized local instructions,
supplements this public contract; it must not be committed or injected into benchmark
subjects.

## File structure

Single-context repo (most repos):

```
/
├── GLOSSARY.md
├── docs/adr/
│   ├── 0001-event-sourced-orders.md
│   └── 0002-postgres-for-write-model.md
└── src/
```

Multi-context repo (presence of `GLOSSARY-MAP.md` at the root):

```
/
├── GLOSSARY-MAP.md
├── docs/adr/                          ← system-wide decisions
└── src/
    ├── ordering/
    │   ├── GLOSSARY.md
    │   └── docs/adr/                  ← context-specific decisions
    └── billing/
        ├── GLOSSARY.md
        └── docs/adr/
```

## Use the glossary's vocabulary

When your output names a domain concept (in an issue title, a refactor proposal, a hypothesis, a test name), use the term as defined in `GLOSSARY.md`. Don't drift to synonyms the glossary explicitly avoids.

If the concept you need isn't in the glossary yet, that's a signal: either you're inventing language the project doesn't use (reconsider) or there's a real gap (note it for `/domain-modeling`).

## Flag ADR conflicts

If your output contradicts an existing ADR, surface it explicitly rather than silently overriding:

> _Contradicts ADR-0007 (event-sourced orders), but worth reopening because…_
