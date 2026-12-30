# Agent and configuration baseline

The shared agent contract is [`../../AGENTS.md`](../../AGENTS.md). This page identifies the
configuration surfaces and their owners so a session does not invent a second contract.
It records the baseline inspected on 2026-11-07 from `92cc08d`; Git records the changes that
establish it. It does not freeze product development or claim that configuration cannot improve.

## Authority and loading

Measurement semantics belong to [`../PRD.md`](../PRD.md),
[`../INVARIANTS.md`](../INVARIANTS.md) and accepted [`../adr/`](../adr/) records.
In particular, ADR 0002 reconciles the earlier cost-only framing with scoped causal verdicts.
Do not revive the earlier framing as a ban on verdicts.

`AGENTS.md` is the shared contract. Keep shared requirements there and use this loading
map when auditing the effective instruction set.

| Runtime | Development session | Check on the machine that runs it |
|---|---|---|
| Claude Code | From v2.1.277, native discovery depends on the Project instructions setting and applicable project or ancestor Claude instruction files. Where those suppress native discovery, use the existing ignored root `CLAUDE.md` to import `@AGENTS.md` once. Keep private workflow pointers there. | Open `/memory` in a fresh repository-root session. Check that the shared contract loaded. Inspect the effective Project instructions setting, applicable ancestor instructions, rules and auto-memory for conflicts. |
| Pi | The development runtime discovers `AGENTS.md` from the agent directory and the working directory's ancestry. Pi 1.8.0 selects `AGENTS.md` ahead of `CLAUDE.md` in the same directory. | Check the installed release and active agent directory. Inspect ancestor files, overrides, project/global settings, and extensions that inject context. Confirm the shared contract in fresh session context using the installed runtime's inspection facilities. |
| Codex | In a trusted project, the normal instruction chain includes user instructions and repository `AGENTS.md` files from root to working directory. An `AGENTS.override.md` can replace the instruction file at its level. | Check `CODEX_HOME`, the selected config profile, instruction overrides and the combined document size limit. Inspect fresh prompt input from the repository root and any working subdirectory with scoped instructions. |

See [Claude Code memory](https://code.claude.com/docs/en/memory) and
[Codex project instructions](https://developers.openai.com/codex/guides/agents-md).

Pi benchmark subjects are launched separately from development sessions. The
[subject launcher](../../src/skill_harness/subject/pi/launcher.py) passes
`--no-context-files` and sets its own treatment inputs. Check the launcher and the
experiment's actual exposure evidence before making a claim about subject context. The
launcher also opts out of ambient skill, prompt-template and extension discovery. It adds
the declared skill roster and capture extension explicitly. These switches control discovery
and do not constitute a filesystem or network boundary. Pi 1.8.0 still discovers
`SYSTEM.md` and `APPEND_SYSTEM.md` under those flags. Verify their absence or declared
contents in the effective subject agent directory and applicable project configuration.
Use the captured request to check prompt provenance. If it differs from the frozen
configuration, stop and investigate before treating the run as evidence.

Private agent skills may supply a workflow, but the public contract must state its required
result without assuming those skills are installed. No other repository administers this one.
Keep session continuity in the active runtime and private records, not a public checkpoint.

## Tracked configuration inventory

| Surface | Responsibility and authority |
|---|---|
| `AGENTS.md`, `CONTRIBUTING.md`, `GLOSSARY.md`, `docs/agents/`, `docs/adr/` | Shared instructions, contribution procedure, vocabulary and accepted decisions. |
| `pyproject.toml` | Package metadata; Hatch build settings; pytest markers and options; Ruff, mypy and Pyright settings. Ruff and strict mypy are the CI authorities, not editor diagnostics. |
| `requirements-ci.txt` | CI dependency constraints. Compare actual installed versions before describing a local run as equivalent. |
| `.pre-commit-config.yaml` | Formatting, parsing, key detection, residue and structural bans. The config is tracked; installation in each checkout is separate. |
| `.gitattributes`, `.gitignore`, `.dockerignore` | Git text handling, publication exclusions and assurance-container build exclusions. An ignore rule does not protect an existing file from checkout or deletion. |
| `.github/workflows/ci.yml` | Lint, types, test matrix, calibration, structural bans, drift, release, dependency and prose gates. Read the current commands rather than copying a second gate list into agent instructions. |
| `.github/workflows/assurance.yml`, `dependency-audit.yml`, `accessibility.yml` | Assurance, dependency and accessibility workflows. |
| `.github/workflows/publish.yml`, `release-authorize.yml`, `pages.yml`, `repo-description-sync.yml` | Package release, release authorization and public-site/repository publication. Configuration work does not authorize a release. |
| `.github/workflows/depersonalization-gate.yml`, `schedule-staleness.yml`, `scorecard.yml`, `triage-label-on-open.yml` | Required residue/publication-boundary check, schedule freshness, security reporting and issue triage. |
| `.github/CODEOWNERS`, `.github/PULL_REQUEST_TEMPLATE.md`, `.github/ISSUE_TEMPLATE/` | Review ownership and contribution templates. Live branch protection, not the template, determines required checks. |
| `.github/dependabot.yml` | Dependency-update scheduling and grouping. Do not merge unrelated update PRs as configuration maintenance. |
| `.config/vale/.vale.ini`, `.config/vale/styles/Taste/*.yml` | Public prose rules. These implement the register stated in `AGENTS.md`. |
| `.github/a11y/axe.json`, `htmlcs.json`, `package.json`, `package-lock.json` | Accessibility runner configuration and its pinned JavaScript dependency tree. |
| `Dockerfile.assurance`, `requirements-assurance-container.txt` | Assurance-container environment. Not an instruction to build or deploy it. |

Paths abbreviated after a directory-qualified entry in the same row share that directory.
Implementation-owned data such as evaluator declarations, migrations, ratifications and frozen
receipts remain under their existing specification and tests; this inventory does not reclassify
them as editable agent preferences.

## Local and inherited surfaces

These were present in the inspected checkout. They are not missing public deliverables.
Do not force-add them, copy their contents into a PR, or relocate credentials.

| Surface | Disposition |
|---|---|
| `CLAUDE.md`, `.claude/reference/` | Ignored private adapter and on-demand workflow detail. Shared requirements route to `AGENTS.md`; older explanations do not override current specifications. |
| `.claude/settings.local.json` | Machine-local permissions and MCP selection. Retain deliberate server exclusions; remove obsolete one-command grants rather than copying them to shared settings. |
| `.claude/state/`, `.claude/worktrees/`, runtime locks | Private or historical runtime material, not shared execution authority. Do not resume from an archived checkpoint merely because it is present. |
| `.vscode/settings.json` | This checkout's Windows `.venv` interpreter path. Not a cross-platform project default. |
| `.editorconfig` | Local editor defaults. `.gitattributes` and executable formatter settings remain the public authorities. |
| `.gitnexusrc`, `.gitnexus/` | Local graph configuration and generated index. Index freshness must be checked before graph evidence is used. Lexical inspection does not require a rebuild. |
| `.git/config`, `.git/info/exclude`, `.git/hooks/` | Per-checkout Git settings, local publication exclusions and installed hooks. Never copy machine paths into tracked configuration. |
| `.venv/`, `uv.lock`, tool caches, local databases and backups | Local environment, resolver output and evidence artifacts excluded by the existing publication boundary. Do not delete them as cleanup. |
| Local plugin reference files | Ignored, integration-specific guidance. Keep private details out of shared instructions; these files do not override the public contract. |
| User-level Claude, Pi and Codex configuration | Inherited instructions, settings, skills and runtime integrations. Inspect the actual active profile and preserve credential, permission and trust boundaries. |

The shared baseline uses normal instruction discovery and the local Claude adapter where
needed. Add project-specific runtime settings only when a verified loading or behavior gap
requires them. Keep private settings in the machine's private configuration.

## Settled baseline and reopening

Keep the shared contract, local adapter and executable settings aligned. Do not undertake
speculative harness work after this baseline lands. A later change needs a concrete failure,
a changed upstream contract or an explicitly authorized capability; identify the owning file
and the evidence that justifies the change. Use the existing PR, checks and independent
exact-head verification procedure. This is a maintenance boundary, not a new hook or judge.

Validation of this change must establish:

- fresh Claude Code, Pi and Codex development sessions load the shared contract;
- the contract appears once in model input where the host exposes it, and private
  adapters, overrides, memory and startup hooks agree with it;
- task-relevant skills are discoverable and invocable under the intended permissions.
  Inspect the active plugin, skill and extension roster before changing it; record the
  effective model, effort and tool controls separately from instruction text;
- evidence names the host, runtime version, working directory and active profile checked;
- the Pi subject launcher excludes ambient discovery as specified and the subject
  profile adds only declared prompt content;
- tracked configuration parses and the existing applicable checks pass;
- the local pre-commit hook resolves the installed checkout environment;
- private files remain excluded from the public diff;
- an independent verifier reviews the exact public head before merge.

Tests establish mechanical behavior, not that these instructions will always be followed.
No paid model evaluation, evidence-store mutation, release, branch-protection change or
statistical-rule change is part of this baseline. Reopen only the surface a demonstrated
problem requires, then verify that change through its existing owner and checks.
