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
  oracle    a second unprivileged user and namespace with no network. It gets
            a read-only copy of the edited tree and the oracle code.

Needs Linux, root (to make the namespaces), util-linux unshare and setpriv,
and two unprivileged users; see README.md.

usage: python3 epoch.py BATTERY FIXTURE ARM OUTDIR
         [--fake SCENARIO.json | --upstream URL --key-env VAR] [--cap USD]
         [--boundary-arm ARM] [--plant REL_PATH ARM] [--model M] [--effort E]
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
SUBJ, ORAC = "vcqsubj", "vcqoracle"
HIDE = ["/mnt", "/root", "/home", "/tmp", "/var/lib/vcq", "/srv"]


def skill_card(skill_dir: Path) -> dict:
    raw = (skill_dir / "SKILL.md").read_text()
    body = raw.split("\n---\n", 1)[1].strip()
    desc = next(ln for ln in raw.splitlines() if ln.startswith("description:"))[
        len("description: ") :
    ]
    title = next(ln for ln in body.splitlines() if ln.startswith("# "))[2:]
    return {"body": body, "fingerprints": [title, desc[:60], body[200:400]]}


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
    ap.add_argument("--fake", help="scenario JSON: a scripted provider instead of the real one")
    ap.add_argument("--cap", type=float, default=2.40)
    ap.add_argument("--model")
    ap.add_argument("--effort")
    ap.add_argument("--boundary-arm", help="adverse control: tell the boundary another arm")
    ap.add_argument(
        "--plant", nargs=2, metavar=("REL_PATH", "ARM"), help="adverse control: plant an arm's card"
    )
    a = ap.parse_args()

    bat = Path(a.battery).resolve()
    man = json.loads((bat / "battery.json").read_text())
    arms = man["arms"]
    if a.arm not in arms:
        sys.exit(f"arm {a.arm!r} not in {sorted(arms)}")
    cards = {k: skill_card(bat / v["skill"]) for k, v in arms.items() if v.get("skill")}
    model, effort = a.model or man["model"], a.effort or man["effort"]
    out = Path(a.outdir).resolve()
    out.mkdir(parents=True, exist_ok=True)

    run = Path("/var/lib/vcq") / uuid.uuid4().hex[:12]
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
        p.write_text(cards[a.plant[1]]["body"])
    for f in ("relay.py", "lo_up.py"):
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
        "forbidden_paths": man["forbidden_paths"] + [str(bat)],
        "expect": json.loads((bat / man["expect"]).read_text()),
        "price_per_mtok": man["price_per_mtok"],
        "spend_cap_usd": a.cap,
        "upstream": upstream,
        "upstream_key_env": None if a.fake else a.key_env,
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
    ns = ["unshare", "-m", "-n", "-p", "-f", "--mount-proc", "--propagation", "private", "sh", "-c"]
    r = subprocess.run([*ns, inner], capture_output=True, text=True, timeout=1800, check=False)
    (out / "cli.txt").write_text(f"rc={r.returncode}\n{r.stdout}\n--stderr--\n{r.stderr}")
    for p in procs:
        p.terminate()
        p.wait()
    verdict = json.loads((log / "verdict.json").read_text())

    shutil.copytree(work, run / "graded", ignore=shutil.ignore_patterns(".claude"))
    shutil.copytree(bat / man["oracle"]["dir"], run / "oracle")
    ou, og = ids(ORAC)
    subprocess.run(
        ["chown", "-R", f"{ou}:{og}", str(run / "graded"), str(run / "oracle")], check=True
    )
    oinner = f"""set -e
mount -t tmpfs -o mode=755 tmpfs /run
mkdir -p /run/o/tree /run/o/lib
mount --bind -o ro {run}/graded /run/o/tree; mount --bind -o ro {run}/oracle /run/o/lib
{hide}
chmod 1777 /tmp
cd /tmp
setpriv --reuid={ou} --regid={og} --clear-groups --inh-caps=-all --bounding-set=-all \
  env -i PATH=/usr/bin:/bin HOME=/tmp \
  python3 /run/o/lib/{man["oracle"]["entry"]} {a.fixture} /run/o/tree
"""
    o = subprocess.run(
        [
            "unshare",
            "-m",
            "-n",
            "-p",
            "-f",
            "--mount-proc",
            "--propagation",
            "private",
            "sh",
            "-c",
            oinner,
        ],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    try:
        oracle = json.loads(o.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        oracle = {"error": o.stdout[-500:] + o.stderr[-500:]}

    result = {
        "battery": man["name"],
        "fixture": a.fixture,
        "arm": a.arm,
        "boundary_arm": cfg["arm"],
        "admissible": verdict["admissible"],
        "inadmissible_reasons": verdict["inadmissible"],
        "access_attempts": verdict["attempts"],
        "cost_usd": round(verdict["cost_usd"], 6),
        "reviewer_requests": verdict["reviewer_requests"],
        "forwarded": verdict["forwarded"],
        "parent_requests": verdict["parent_requests"],
        "auxiliary": verdict["auxiliary"],
        "cli_rc": r.returncode,
        "seconds": round(time.time() - t0, 1),
        "oracle": oracle
        if verdict["admissible"]
        else {"withheld": "epoch inadmissible", "would_be": oracle},
    }
    shutil.copytree(log, out / "evidence", dirs_exist_ok=True)
    shutil.copytree(
        work, out / "workspace", dirs_exist_ok=True, ignore=shutil.ignore_patterns(".claude")
    )
    (out / "result.json").write_text(json.dumps(result, indent=2))
    shutil.rmtree(run, ignore_errors=True)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
