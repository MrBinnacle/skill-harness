# Native Claude Code execution boundary

This runs a skill experiment through the mechanism the skill is actually deployed with: a Claude Code custom agent whose `skills:` field preloads the card. One admissibility boundary decides whether each epoch counts. It is card-agnostic. The battery for each card is kept private, outside this repository, because its hidden oracle worlds are the answers.

Observed engineering failure → reconstructed environment → native agent execution → hidden executable oracle → comparative evidence → product decision.

## Parts

| File | Role |
|---|---|
| `epoch.py` | Runs one epoch. The subject runs sealed: non-root, in its own mount, network and pid namespaces, with no key, no network and no view of the battery. The boundary holds the key. The oracle runs in a second sealed namespace on a read-only copy of the edited tree. |
| `boundary.py` | Scripts the parent session: one Agent call, so the parent costs $0 and can't vary. It checks each reviewer request for treatment delivery, contamination, subject identity and oracle text, and refuses on a violation. It prices every exchange against the cap and keeps all evidence in `verdict.json`. |
| `adverse_controls.py` | Zero-spend qualification of the boundary on a battery: 13 scripted epochs, each with a known classification. |
| `fake_provider.py` | Scripted stand-in for the API, used by the controls. |
| `stub_api.py` | Request-only capture stub, for qualifying a new Claude Code version's request shape. |
| `relay.py`, `lo_up.py` | The subject's only network route, which goes to the boundary socket, and loopback set-up inside its namespace. |

## What qualification found (Claude Code 2.1.353, 2026-12-20)

- `skills:` preloads the full card **only when the agent runs as a subagent**. `claude -p --agent X` ignores it, and its request carries no card. Configuration does not establish exposure: observe it at the request boundary.
- Leave `Skill` out of the parent's `--tools`, or the parent sees every card's description. `--tools` also bounds the subagent, so list the reviewer's tools there too.
- In `-p` mode the reviewer's `Write` is denied unless the session runs `--permission-mode bypassPermissions`. Without that flag, every arm scores zero while every request check passes. Observe the effect on the workspace, not just the request.
- `--disable-slash-commands` removes the preload. `--bare` stops custom agents from loading.

## Battery layout

`battery.json` names the task, the fixtures directory, the oracle (`dir`, `entry`, called as `entry FIXTURE TREE`, printing one JSON line with `result`) and, for each arm, its agent file and optional skill directory. It also names `expect.json` and the subject identity frozen from a qualification capture, the model, effort and parent tools, the price table, the oracle-only fingerprints and the forbidden paths. `scenarios/` holds the fake-provider scripts the adverse controls use.

## Requirements

Linux, root to create the namespaces, util-linux `unshare` and `setpriv`, Claude Code on `PATH` at `/opt/node22/bin` (adjust in `epoch.py`), and two unprivileged users:

```sh
useradd -M -s /usr/sbin/nologin vcqsubj; useradd -M -s /usr/sbin/nologin vcqoracle
python3 adverse_controls.py /path/to/battery /tmp/controls   # must print BOUNDARY QUALIFIED
python3 epoch.py /path/to/battery F1 null /tmp/e1 --cap 1.00  # live: real key in ANTHROPIC_API_KEY, boundary only
```

**Limits.**
- The cap is checked before each forward, so one response can overshoot it. Back it with a dedicated key that has a Console spend limit.
- Contamination is detected by fingerprint: card title, description and a body excerpt. A paraphrased card would pass.
- Native Windows isn't supported. Run it in a Linux container or WSL2.
