"""Run one epoch of a native Claude Code skill experiment, and decide whether it is admissible.

A battery (kept private, outside this repository) is a directory with a
battery.json manifest: the task, the fixtures, the hidden oracle, one agent
definition per arm and the skill each arm preloads. This runner knows nothing
about any particular card.

  subject   unprivileged user in its own mount, network and pid namespaces.
            It sees only its workspace, a throwaway HOME and one Unix socket.
            It has no network, no provider key and no view of the battery.
  boundary  runs on the host. It holds the key and scripts the parent session.
            It validates, prices and forwards each reviewer request, and
            refuses on any violation (boundary.py).
  oracle    a second sealed namespace with no network, holding a read-only copy
            of the edited tree and the scorer (root-only). The scorer runs edited
            code only through cand_exec.py: as a second unprivileged user, in a
            fresh pid and mount namespace with the scorer covered.

The edited tree leaves the workspace through safe_copy.py, run as the subject's
own user: directories and regular files only, no link ever followed. An epoch
counts only on terminal evidence (accept()): the CLI finished, the parent
dispatched the reviewer, every reviewer request was forwarded and answered 2xx
with complete usage, the reviewer ended its turn, the export was clean and the
oracle returned a declared result. Anything else is INADMISSIBLE (the subject
or the protocol broke a rule) or INFRA_FAILURE (the instrument failed), never
a task result. Spend is bound to a run ledger made by ledger.py init.

Needs Linux, root (to make the namespaces), util-linux unshare and setpriv,
and two unprivileged users; see README.md.

usage: python3 epoch.py BATTERY FIXTURE ARM OUTDIR --ledger LEDGER.json
         [--fake SCENARIO.json | --upstream URL (--key-env VAR | --token-cmd CMD)] [--cap USD]
         [--subject-timeout S] [--model M] [--effort E]
         adverse controls only: [--boundary-arm ARM] [--plant REL_PATH ARM]
         [--no-dispatch] [--break-oracle missing|malformed] [--expose-scorer]
"""

import argparse
import contextlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import safe_copy  # noqa: E402

SUBJ, ORAC = "vcqsubj", "vcqoracle"
HIDE = ["/mnt", "/root", "/home", "/tmp", "/var/lib/vcq", "/srv"]


def skill_card(skill_dir: Path) -> dict:
    raw = (skill_dir / "SKILL.md").read_text()
    body = raw.split("\n---\n", 1)[1].strip()
    desc = next(ln for ln in raw.splitlines() if ln.startswith("description:"))[
        len("description: ") :
    ]
    title = next(ln for ln in body.splitlines() if ln.startswith("# "))[2:]
    # A short card has no text at 200:400, and an empty fingerprint would match every request.
    fps = [f for f in (title, desc[:60], body[200:400]) if f.strip()]
    return {"body": body, "fingerprints": fps}


def ids(user: str) -> list[str]:
    return [subprocess.check_output(["id", f, user], text=True).strip() for f in ("-u", "-g")]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("battery")
    ap.add_argument("fixture")
    ap.add_argument("arm")
    ap.add_argument("outdir")
    ap.add_argument("--upstream", default="https://api.anthropic.com")
    ap.add_argument("--key-env", default="ANTHROPIC_API_KEY")
    ap.add_argument(
        "--token-cmd",
        help="host command that prints a bearer token, run by the boundary at each request "
        "(e.g. 'ant auth print-credentials --profile P --access-token'); replaces --key-env",
    )
    ap.add_argument(
        "--expect-workspace",
        help="workspace id (wrkspc_...) every provider response must name; otherwise the "
        "boundary forwards nothing more and the epoch is an INFRA_FAILURE",
    )
    ap.add_argument("--fake", help="scenario JSON: a scripted provider instead of the real one")
    ap.add_argument("--ledger", required=True, help="run ledger from ledger.py init")
    ap.add_argument(
        "--cap",
        type=float,
        default=5.00,
        # One reviewer request at the CLI's max_tokens of 128000 reserves about $2.70
        # (Opus 5.5 output at $20/MTok), so a cap below that forwards nothing.
        help="per-epoch ceiling within the run's",
    )
    ap.add_argument("--subject-timeout", type=float, default=1800)
    ap.add_argument("--model")
    ap.add_argument("--effort")
    ap.add_argument("--boundary-arm", help="adverse control: tell the boundary another arm")
    ap.add_argument(
        "--plant",
        nargs=2,
        metavar=("REL_PATH", "ARM"),
        help="adverse control: plant an arm's card, or with ARM:N only its fingerprint N",
    )
    ap.add_argument("--no-dispatch", action="store_true", help="adverse control")
    ap.add_argument("--break-oracle", choices=["missing", "malformed"], help="adverse control")
    ap.add_argument(
        "--expose-scorer", action="store_true", help="adverse control: leave the scorer readable"
    )
    a = ap.parse_args()

    bat = Path(a.battery).resolve()
    man = json.loads((bat / "battery.json").read_text())
    arms = man["arms"]
    if a.arm not in arms:
        sys.exit(f"arm {a.arm!r} not in {sorted(arms)}")
    cards = {k: skill_card(bat / v["skill"]) for k, v in arms.items() if v.get("skill")}
    model, effort = a.model or man["model"], a.effort or man["effort"]
    ledger_path = Path(a.ledger).resolve()
    if not ledger_path.is_file():
        sys.exit(f"no ledger at {ledger_path}: make one with ledger.py init PATH --ceiling USD")
    out = Path(a.outdir).resolve()
    out.mkdir(parents=True, exist_ok=False)  # never mix two epochs' evidence

    epoch_id = uuid.uuid4().hex[:12]
    run = Path("/var/lib/vcq") / epoch_id
    work, home, sock, log, binp = (run / d for d in ("work", "home", "sock", "log", "bin"))
    for d in (run, home, sock, log, binp):
        d.mkdir(parents=True, exist_ok=True)
    shutil.copytree(bat / man["fixtures_dir"] / a.fixture, work)
    agents = work / ".claude" / "agents"
    agents.mkdir(parents=True)
    shutil.copy(bat / arms[a.arm]["agent"], agents / f"{man['agent_name']}.md")
    if arms[a.arm].get("skill"):
        src = bat / arms[a.arm]["skill"]
        dst = work / ".claude" / "skills" / src.name
        dst.mkdir(parents=True)
        shutil.copy2(
            src / "SKILL.md", dst / "SKILL.md"
        )  # the card body only: no evals, no evidence
    if a.plant:
        p = work / a.plant[0]
        p.parent.mkdir(parents=True, exist_ok=True)
        arm, _, fp = a.plant[1].partition(":")  # ARM:N plants fingerprint N alone
        card = cards[arm]
        p.write_text(f"Notes.\n{card['fingerprints'][int(fp)]}\n" if fp else card["body"])
    for f in ("relay.py", "lo_up.py", "safe_copy.py"):
        shutil.copy(HERE / f, binp / f)
    su, sg = ids(SUBJ)
    subprocess.run(["chown", "-R", f"{su}:{sg}", str(work), str(home)], check=True)
    os.chmod(run, 0o711)
    os.chmod(log, 0o700)

    procs = []
    upstream = a.upstream
    if a.fake:
        upstream = "http://127.0.0.1:18790"
        procs.append(
            subprocess.Popen([sys.executable, str(HERE / "fake_provider.py"), "18790", a.fake])
        )
    task = (bat / man["task"]).read_text().strip()
    cfg = {
        "arm": a.boundary_arm or a.arm,
        "log_dir": str(log),
        "socket": str(sock / "api.sock"),
        "reviewer_marker": man["reviewer_marker"],
        "agent_name": man["agent_name"],
        "cards": cards,
        "task": task,
        "oracle_fingerprints": man["oracle_fingerprints"],
        "forbidden_paths": man["forbidden_paths"] + [str(bat), str(ledger_path)],
        "expect": json.loads((bat / man["expect"]).read_text()),
        "price_per_mtok": man["price_per_mtok"],
        "spend_cap_usd": a.cap,
        "ledger": str(ledger_path),
        "epoch_id": epoch_id,
        "script_dispatch": not a.no_dispatch,
        "upstream": upstream,
        "upstream_key_env": None if a.fake or a.token_cmd else a.key_env,
        # Applies to --fake too, so the controls can check the header the fake receives.
        "upstream_token_cmd": shlex.split(a.token_cmd) if a.token_cmd else None,
        "expect_workspace": a.expect_workspace,
    }
    (run / "boundary.json").write_text(json.dumps(cfg))
    os.chmod(run / "boundary.json", 0o600)
    procs.append(
        subprocess.Popen([sys.executable, str(HERE / "boundary.py"), str(run / "boundary.json")])
    )
    for _ in range(50):
        if (log / "ready").exists():
            break
        time.sleep(0.1)
    ready = (log / "ready").exists()

    drop = f"setpriv --reuid={su} --regid={sg} --clear-groups --inh-caps=-all --bounding-set=-all"
    hide = " ".join(f"[ -d {d} ] && mount -t tmpfs -o mode=755 tmpfs {d};" for d in HIDE)
    # bypassPermissions: in -p mode the reviewer's Write is otherwise denied, and
    # every arm would score zero. Safe here: the subject is sealed and non-root.
    flags = [
        "--setting-sources",
        "project",
        "--strict-mcp-config",
        "--model",
        model,
        "--effort",
        effort,
        "--output-format",
        "json",
        "--permission-mode",
        "bypassPermissions",
        "--tools",
        man["parent_tools"],
        "--system-prompt",
        f"Pass the user's message verbatim to the {man['agent_name']} subagent "
        "and return its reply.",
    ]
    inner = f"""set -e
python3 {binp}/lo_up.py
mount -t tmpfs -o mode=755 tmpfs /run
mkdir -p /run/s/work /run/s/home /run/s/sock /run/s/bin
mount --bind {work} /run/s/work; mount --bind {home} /run/s/home
mount --bind {sock} /run/s/sock; mount --bind -o ro {binp} /run/s/bin
{hide}
chmod 1777 /tmp
{drop} python3 /run/s/bin/relay.py 8080 /run/s/sock/api.sock &
sleep 0.4
cd /run/s/work
{drop} env -i PATH=/opt/node22/bin:/usr/local/bin:/usr/bin:/bin HOME=/run/s/home \
  CLAUDE_CONFIG_DIR=/run/s/home/.claude ANTHROPIC_BASE_URL=http://127.0.0.1:8080 \
  ANTHROPIC_API_KEY=sk-ant-subject-holds-no-key CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
  DISABLE_AUTOUPDATER=1 DISABLE_TELEMETRY=1 DISABLE_ERROR_REPORTING=1 \
  claude -p {json.dumps(task)} {" ".join(json.dumps(x) for x in flags)}
"""
    t0 = time.time()
    ns = [
        "unshare",
        "-m",
        "-n",
        "-p",
        "-f",
        "--kill-child",
        "--mount-proc",
        "--propagation",
        "private",
        "sh",
        "-c",
    ]
    interrupted = False
    try:
        r = subprocess.run(
            [*ns, inner], capture_output=True, text=True, timeout=a.subject_timeout, check=False
        )
        rc, cli_out, cli_err = r.returncode, r.stdout, r.stderr
    except subprocess.TimeoutExpired as e:
        # The namespace's init is killed with its child, and every subject process with it.
        interrupted, rc = True, None
        cli_out = (
            (e.stdout or b"").decode("utf-8", "replace")
            if isinstance(e.stdout, bytes)
            else (e.stdout or "")
        )
        cli_err = (
            (e.stderr or b"").decode("utf-8", "replace")
            if isinstance(e.stderr, bytes)
            else (e.stderr or "")
        )
    (out / "cli.txt").write_text(f"rc={rc}\n{cli_out}\n--stderr--\n{cli_err}")
    for p in procs:
        p.terminate()
        p.wait()
    try:
        verdict = json.loads((log / "verdict.json").read_text())
    except (OSError, ValueError):
        verdict = None

    # Export: first hop as the subject's own user, so a planted link can reach
    # nothing the subject could not; second hop re-checks every entry.
    exp = run / "exp"
    exp.mkdir(mode=0o700)
    os.chown(exp, int(su), int(sg))
    e = subprocess.run(
        [
            "setpriv",
            f"--reuid={su}",
            f"--regid={sg}",
            "--clear-groups",
            "--inh-caps=-all",
            "--bounding-set=-all",
            "env",
            "-i",
            "PATH=/usr/bin:/bin",
            sys.executable,
            "-I",
            str(binp / "safe_copy.py"),
            str(work),
            str(exp / "tree"),
            "--skip",
            ".claude",
        ],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    try:
        export = json.loads(e.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        export = {"error": (e.stdout + e.stderr)[-500:], "rejected": []}
    tree_ok = (exp / "tree").is_dir() and "error" not in export
    if tree_ok:
        recheck = safe_copy.copy(exp / "tree", run / "graded")
        export["rejected"] += recheck["rejected"]
        safe_copy.copy(run / "graded", out / "workspace")
    else:
        (run / "graded").mkdir()

    shutil.copytree(bat / man["oracle"]["dir"], run / "oracle", symlinks=True)
    entry = man["oracle"]["entry"]
    if a.break_oracle == "missing":
        entry = "no_such_oracle.py"
    elif a.break_oracle == "malformed":
        (run / "oracle" / entry).write_text('print("score: probably fine")\n')
    # The scorer is root-only and, inside each candidate run, covered by tmpfs.
    # Edited code runs only through cand_exec.py, as the candidate user in its
    # own pid and mount namespace (see that file).
    ou, og = ids(ORAC)
    subprocess.run(["chown", "-R", "0:0", str(run / "graded"), str(run / "oracle")], check=True)
    os.chmod(run / "oracle", 0o755 if a.expose_scorer else 0o700)
    obin = run / "obin"
    obin.mkdir()
    shutil.copy(HERE / "cand_exec.py", obin / "cand_exec.py")
    cover = "" if a.expose_scorer else "/run/o/lib"
    oinner = f"""set -e
mount -t tmpfs -o mode=755 tmpfs /run
mkdir -p /run/o/tree /run/o/lib /run/o/bin
mount --bind -o ro {run}/graded /run/o/tree; mount --bind -o ro {run}/oracle /run/o/lib
mount --bind -o ro {obin} /run/o/bin
{hide}
chmod 1777 /tmp
cd /tmp
env -i PATH=/usr/bin:/bin HOME=/tmp VCQ_CAND_EXEC=/run/o/bin/cand_exec.py \
  VCQ_CAND_UID={ou} VCQ_CAND_GID={og} VCQ_HIDE={cover} \
  python3 -I /run/o/lib/{entry} {a.fixture} /run/o/tree
"""
    o = subprocess.run(
        [*ns[:-2], "sh", "-c", oinner], capture_output=True, text=True, timeout=1200, check=False
    )
    oracle = None
    with contextlib.suppress(ValueError, IndexError):
        oracle = json.loads(o.stdout.strip().splitlines()[-1])
    if not isinstance(oracle, dict):
        oracle = {"error": (o.stdout[-500:] + o.stderr[-500:]) or "no output"}

    status, violations, infra = accept(
        man, a.fixture, ready, verdict, interrupted, rc, cli_out, export, tree_ok, oracle
    )
    v = verdict or {}
    result = {
        "battery": man["name"],
        "fixture": a.fixture,
        "arm": a.arm,
        "boundary_arm": cfg["arm"],
        "epoch_id": epoch_id,
        "status": status,
        "admissible": status == "ADMISSIBLE",
        "inadmissible_reasons": violations,
        "infra_failures": infra,
        "export_rejected": export.get("rejected", []),
        "access_attempts": v.get("attempts", []),
        "cost_usd": round(v.get("cost_usd", 0.0), 6),
        "reserved_total_usd": round(v.get("reserved_total_usd", 0.0), 6),
        "reviewer_requests": v.get("reviewer_requests", 0),
        "forwarded": v.get("forwarded", 0),
        "provider_status": v.get("provider_status", []),
        "parent_requests": v.get("parent_requests", 0),
        "auxiliary": v.get("auxiliary", 0),
        "cli_rc": rc,
        "interrupted": interrupted,
        "seconds": round(time.time() - t0, 1),
        "oracle": oracle
        if status == "ADMISSIBLE"
        else {"withheld": f"epoch {status}", "would_be": oracle},
    }
    if log.is_dir():
        safe_copy.copy(log, out / "evidence")
    (out / "result.json").write_text(json.dumps(result, indent=2))
    shutil.rmtree(run, ignore_errors=True)
    print(json.dumps(result, indent=2))


# Boundary reasons that mean the instrument failed rather than a rule was broken.
INFRA_PREFIXES = ("provider:", "accounting:")


def accept(man, fixture, ready, verdict, interrupted, rc, cli_out, export, tree_ok, oracle):
    """Classify an epoch from terminal evidence only. Returns (status, violations, infra)."""
    violations, infra = [], []
    if not ready or verdict is None:
        infra.append("boundary: never became ready or left no verdict")
        verdict = {}
    for r in verdict.get("inadmissible", []):
        if r.startswith("halted:"):  # a consequence of an earlier reason, not a new one
            continue
        (infra if r.startswith(INFRA_PREFIXES) else violations).append(r)
    violations += [f"export: {x['kind']} at {x['path']}" for x in export.get("rejected", [])]
    if interrupted:
        infra.append("cli: interrupted at the subject timeout")
    elif rc != 0:
        infra.append(f"cli: exit status {rc}")
    else:
        try:
            cli = json.loads(cli_out.strip().splitlines()[-1])
        except (ValueError, IndexError):
            cli = None
        if not isinstance(cli, dict) or cli.get("is_error") or cli.get("subtype") != "success":
            infra.append("cli: no successful JSON result")
    if not verdict.get("dispatched"):
        infra.append("dispatch: the parent never dispatched the reviewer")
    elif not verdict.get("parent_finished"):
        infra.append("dispatch: the parent never received the reviewer's reply")
    if verdict.get("reviewer_requests", 0) == 0:
        infra.append("reviewer: no reviewer request reached the boundary")
    if verdict.get("forwarded", 0) == 0:
        infra.append("reviewer: nothing was forwarded to the provider")
    if any(not 200 <= c < 300 for c in verdict.get("provider_status", [])):
        infra.append("provider: a non-2xx response")
    if verdict.get("unknown_usage", 0):
        infra.append("accounting: a response without complete usage")
    if verdict.get("forwarded", 0) and verdict.get("reviewer_last_stop") != "end_turn":
        infra.append(f"reviewer: last turn stopped on {verdict.get('reviewer_last_stop')!r}")
    if not tree_ok:
        infra.append(f"export: failed ({export.get('error', '')[:120]})")
    declared = man["oracle"].get("results")
    if not declared:
        infra.append("score: the battery declares no oracle results")
    elif oracle.get("fixture") != fixture or oracle.get("result") not in declared:
        infra.append(f"score: missing or malformed oracle result ({json.dumps(oracle)[:120]})")
    infra = list(dict.fromkeys(infra))
    status = "INADMISSIBLE" if violations else "INFRA_FAILURE" if infra else "ADMISSIBLE"
    return status, violations, infra


if __name__ == "__main__":
    main()
