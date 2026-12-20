"""The run-wide spend ledger: the one authorized ceiling a run may spend against.

A ledger is a JSON file made once, by the person authorizing spend, with its
ceiling. Every epoch of the run reserves against it before each forwarded
request and settles after. A reservation is the request's worst-case cost, so
the ledger's charged total never exceeds the ceiling, whatever the provider
returns. A reservation that is never settled, or settled without known usage,
stays charged at its worst case. Concurrent reservations, from threads or
from epochs run side by side, serialise on an exclusive lock of the file.

usage: python3 ledger.py init PATH --ceiling USD
       python3 ledger.py show PATH
"""

import argparse
import fcntl
import json
import os
import sys
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def _locked(path: Path):
    fd = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with os.fdopen(os.dup(fd), "r+") as fh:
            data = json.load(fh)
            yield data
            fh.seek(0)
            fh.truncate()
            json.dump(data, fh, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def charged(data: dict) -> float:
    return data["settled_usd"] + sum(data["reserved"].values())


def init(path: Path, ceiling: float) -> None:
    if ceiling <= 0:
        sys.exit("ceiling must be positive")
    data = {"ceiling_usd": ceiling, "settled_usd": 0.0, "reserved": {}, "entries": []}
    with open(path, "x") as fh:  # never overwrite an existing ledger
        json.dump(data, fh, indent=1)


def reserve(path: Path, key: str, amount: float) -> tuple[bool, float, float]:
    """Reserve `amount` under `key`. Returns (granted, charged_before, ceiling)."""
    with _locked(path) as d:
        before = charged(d)
        if key in d["reserved"] or before + amount > d["ceiling_usd"]:
            return False, before, d["ceiling_usd"]
        d["reserved"][key] = amount
        return True, before, d["ceiling_usd"]


def settle(path: Path, key: str, actual: float | None, note: str = "") -> float:
    """Replace a reservation with the actual cost. `actual=None` means usage is
    unknown: the reservation stays charged in full. Returns the amount charged."""
    with _locked(path) as d:
        held = d["reserved"].pop(key)
        cost = held if actual is None else actual
        d["settled_usd"] += cost
        d["entries"].append({"key": key, "reserved": held, "charged": cost, "note": note})
        return cost


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["init", "show"])
    ap.add_argument("path")
    ap.add_argument("--ceiling", type=float)
    a = ap.parse_args()
    p = Path(a.path)
    if a.cmd == "init":
        if a.ceiling is None:
            sys.exit("init needs --ceiling")
        init(p, a.ceiling)
    with _locked(p) as d:
        print(json.dumps({"ceiling_usd": d["ceiling_usd"], "charged_usd": charged(d)}, indent=1))


if __name__ == "__main__":
    main()
