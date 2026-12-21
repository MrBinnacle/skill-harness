# Native Claude Code execution boundary

This runs a skill experiment through the mechanism the skill is actually deployed with: a Claude Code custom agent whose `skills:` field preloads the card. One admissibility boundary decides whether each epoch counts. It is card-agnostic. The battery for each card is kept private, outside this repository, because its hidden oracle worlds are the answers.

Observed engineering failure → reconstructed environment → native agent execution → hidden executable oracle → comparative evidence → product decision.

## Parts

| File | Role |
|---|---|
| `epoch.py` | Runs one epoch. The subject runs sealed: non-root, in its own mount, network and pid namespaces, with no key, no network and no view of the battery. The boundary holds the key. The edited tree leaves through `safe_copy.py`, run as the subject's own user. The oracle runs in a second sealed namespace on a read-only copy. `accept()` classifies the epoch from terminal evidence only: `ADMISSIBLE`, `INADMISSIBLE` (a rule was broken) or `INFRA_FAILURE` (the instrument failed, never a task result). |
| `boundary.py` | Scripts the parent session: one Agent call, so the parent costs $0 and can't vary. It checks each reviewer request for treatment delivery, contamination, subject identity and oracle text, and refuses on a violation. Before forwarding, it reserves each request's worst case (request bytes at the dearest input rate plus `max_tokens` at the output rate) against the epoch cap and the run ledger. It settles from reported usage, and keeps all evidence in `verdict.json`. It never declares an epoch admissible. |
| `ledger.py` | The run's one authorized ceiling. Reservations serialise on a file lock. Usage that is unknown or incomplete stays charged at its worst case. |
| `safe_copy.py` | Copies directories and regular files only, with `lstat` and `O_NOFOLLOW`. Symlinks, FIFOs, sockets, devices and hard links are rejected, and a rejection voids the epoch. |
| `adverse_controls.py` | Zero-spend qualification on a battery: 32 scripted epochs, each with a known classification, plus a two-epoch run-ceiling case and a 40-process reservation race. The controls cover the original 13; a host sentinel reached through planted links; zero dispatch; an interrupted epoch; a 529; a truncated stream; usage that is missing or over the reservation; an oracle that is missing or malformed; the bearer transport (right, wrong, failing and absent token, with the token kept out of the epoch's output); the billing scope (only three response headers recorded; a reply from another workspace, or naming none, stops forwarding); and each of a card's three contamination fingerprints, planted alone. |
| `fake_provider.py` | Scripted stand-in for the API, used by the controls. |
| `stub_api.py` | Request-only capture stub, for qualifying a new Claude Code version's request shape. |
| `relay.py`, `lo_up.py` | The subject's only network route, which goes to the boundary socket, and loopback set-up inside its namespace. |

## What qualification found (Claude Code 2.1.353, 2026-12-20)

- `skills:` preloads the full card **only when the agent runs as a subagent**. `claude -p --agent X` ignores it, and its request carries no card. Configuration does not establish exposure: observe it at the request boundary.
- Leave `Skill` out of the parent's `--tools`, or the parent sees every card's description. `--tools` also bounds the subagent, so list the reviewer's tools there too.
- In `-p` mode the reviewer's `Write` is denied unless the session runs `--permission-mode bypassPermissions`. Without that flag, every arm scores zero while every request check passes. Observe the effect on the workspace, not just the request.
- `--disable-slash-commands` removes the preload. `--bare` stops custom agents from loading.

## Which commit ran which study

| Study | Date | Runner commit | Battery |
|---|---|---|---|
| Null screen, attempt 2 (40 epochs) | 2026-12-20 | `8d06aa3` | ai-knowledge `9a658f2`, `experiments/vacuous-check` |
| Comparison (144 epochs) | 2026-12-20 | `f4dfd63` | ai-knowledge `9a658f2`, `experiments/vacuous-check` |

Later commits change the boundary and do not alter these studies; rerun a study from its own commit. `053c66a` records billing-scope headers. The commit after it fixes a contamination fingerprint that never matched: `skill_card()` takes `body[200:400]`, which holds newlines, and the boundary searched for it in JSON text where newlines are escaped. An independent reconstruction of the comparison (Gemini, through agy, 2026-12-21) found the defect. Its own scan found no contamination in the 144 epochs.

## Battery layout

`battery.json` names the task, the fixtures directory, the oracle (`dir`, `entry`, called as `entry FIXTURE TREE`, printing one JSON line with `result`) and, for each arm, its agent file and optional skill directory. It also names `expect.json` and the subject identity frozen from a qualification capture, the model, effort and parent tools, the price table, the oracle-only fingerprints and the forbidden paths. `scenarios/` holds the fake-provider scripts the adverse controls use.

## Requirements

Linux, root to create the namespaces, util-linux `unshare` and `setpriv`, Claude Code on `PATH` at `/opt/node22/bin` (adjust in `epoch.py`), and two unprivileged users:

```sh
useradd -M -s /usr/sbin/nologin vcqsubj; useradd -M -s /usr/sbin/nologin vcqoracle
python3 adverse_controls.py /path/to/battery /tmp/controls   # must print BOUNDARY QUALIFIED
python3 ledger.py init /root/run-ledger.json --ceiling 15.00  # the spend the operator authorized for this run
python3 epoch.py /path/to/battery F1 null /tmp/e1 --ledger /root/run-ledger.json   # live: key in ANTHROPIC_API_KEY, boundary only
# or, with no key: an ant CLI profile signed in once (ant auth login --profile P), host-only
python3 epoch.py /path/to/battery F1 null /tmp/e1 --ledger /root/run-ledger.json \
  --token-cmd "/path/to/ant auth print-credentials --profile P --access-token"
```

With `--expect-workspace wrkspc_...`, every provider reply must name that workspace in `anthropic-workspace-id`; on the first that does not, the boundary forwards nothing more and the epoch is an INFRA_FAILURE (`accounting: workspace mismatch`). The boundary records `anthropic-workspace-id`, `anthropic-organization-id` and `request-id` from each reply in the evidence, and no other response header.

With `--token-cmd`, the boundary runs the command at each forwarded request and sends `Authorization: Bearer <token>` instead of `x-api-key`. `ant` refreshes an expired token, so a run outlives the token's lifetime. Keep `ant` and its config under a path the subject can't see (`/root` is hidden).

**Limits.**
- The worst-case bound assumes no more than one input token per request byte. Claude Code sends `max_tokens` 128000, so each reviewer request reserves about $2.70 at Opus 5.5 prices: the epoch cap must be above that, and the run ceiling needs that much headroom over expected spend. A dedicated key with a Console spend limit remains a second, independent bound.
- The ledger bounds *reserved* spend under that modeled bound (price table and tokens per byte). It is not an unconditional ceiling on provider billing. If the provider charges more than the reservation, `settle()` records the actual cost and the boundary voids the epoch, but only after the exchange. So the ceiling an operator authorizes is a ceiling on modeled worst case. The Console spend limit on the key is the only hard billing stop.
- A non-2xx response, or a response with no usage, is charged at its full reservation. That may overstate spend, but never understates it.
- `battery.json`'s `oracle.results` must list the allowed result labels. An epoch is scored only if the oracle prints one of them for the right fixture.
- Contamination is detected by fingerprint: card title, description and a body excerpt. A paraphrased card would pass.
- Native Windows isn't supported. Run it in a Linux container or WSL2.
