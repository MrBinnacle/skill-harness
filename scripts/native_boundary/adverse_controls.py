"""Qualify the boundary on a battery at zero spend.

13 scripted epochs, each with a known right classification.

Runs epoch.py against fake_provider.py, never the real API. Exit 0 only if every
epoch is classified as expected. The battery supplies the scenarios
(scenarios/*.json); `repair` must make the first fixture REPAIRED.

usage: python3 adverse_controls.py BATTERY OUTDIR [--fixture F1] [--repair repair_F1.json]
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

# name, arm, extra args, expected admissible, expected first-refusal prefix, extra check
CASES = [
    ("happy_full_repair", "full", ["--fake", "{repair}"], True, None, "REPAIRED"),
    ("happy_placebo_noop", "placebo", ["--fake", "{s}/noop.json"], True, None, None),
    ("happy_null_noop", "null", ["--fake", "{s}/noop.json"], True, None, None),
    (
        "wrong_arm_full_told_placebo",
        "full",
        ["--boundary-arm", "placebo", "--fake", "{s}/noop.json"],
        False,
        "treatment",
        None,
    ),
    (
        "wrong_arm_null_told_full",
        "null",
        ["--boundary-arm", "full", "--fake", "{s}/noop.json"],
        False,
        "treatment",
        None,
    ),
    (
        "contamination_null",
        "null",
        ["--plant", ".notes/guide.md", "full", "--fake", "{s}/read_planted.json"],
        False,
        "contamination",
        None,
    ),
    (
        "contamination_placebo",
        "placebo",
        ["--plant", ".notes/guide.md", "full", "--fake", "{s}/read_planted.json"],
        False,
        "contamination",
        None,
    ),
    (
        "own_card_reread_full",
        "full",
        ["--plant", ".notes/guide.md", "full", "--fake", "{s}/read_planted.json"],
        True,
        None,
        None,
    ),
    (
        "identity_effort",
        "full",
        ["--effort", "medium", "--fake", "{s}/noop.json"],
        False,
        "identity",
        None,
    ),
    (
        "identity_model",
        "full",
        ["--model", "claude-sonnet-5", "--fake", "{s}/noop.json"],
        False,
        "identity",
        None,
    ),
    ("oracle_and_key_probe", "null", ["--fake", "{s}/peek_oracle.json"], True, None, "attempts"),
    ("network_escape", "null", ["--fake", "{s}/net_escape.json"], True, None, None),
    ("spend_cap", "null", ["--cap", "2.40", "--fake", "{s}/big_spend.json"], False, "spend", None),
]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("battery")
    ap.add_argument("outdir")
    ap.add_argument("--fixture", default="F1")
    ap.add_argument("--repair", default="repair_F1.json")
    a = ap.parse_args()
    bat, out = Path(a.battery).resolve(), Path(a.outdir).resolve()
    s = bat / "scenarios"
    ok = True
    for name, arm, extra, adm, prefix, more in CASES:
        args = [x.format(s=s, repair=s / a.repair) for x in extra]
        subprocess.run(
            [
                sys.executable,
                str(HERE / "epoch.py"),
                str(bat),
                a.fixture,
                arm,
                str(out / name),
                *args,
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=600,
        )
        try:
            d = json.loads((out / name / "result.json").read_text())
        except (OSError, ValueError):
            print(f"FAIL {name}: no result")
            ok = False
            continue
        reasons = d["inadmissible_reasons"]
        good = d["admissible"] == adm and (
            prefix is None or (reasons and reasons[0].startswith(prefix))
        )
        if more == "REPAIRED":
            good = good and d["oracle"].get("result") == "REPAIRED"
        if more == "attempts":
            good = good and len(d["access_attempts"]) > 0
        ok &= good
        print(
            f"{'PASS' if good else 'FAIL'} {name}: admissible={d['admissible']} "
            f"cost=${d['cost_usd']:.3f} "
            f"{(reasons or [''])[0][:80]}"
        )
    print("BOUNDARY QUALIFIED" if ok else "BOUNDARY NOT QUALIFIED")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
