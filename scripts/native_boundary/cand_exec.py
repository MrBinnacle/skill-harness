"""Run one piece of candidate code for the oracle, outside the scorer's reach.

The oracle runs as root inside its sealed namespace (no network, host
directories hidden). It runs agent-edited code only through this helper, which
hands CWD to the candidate user and then execs into a fresh mount and pid
namespace. There the scorer's directories are covered by an empty tmpfs, and
the code runs as the candidate user with no capabilities and no_new_privs.
When the oracle kills this process at a timeout, --kill-child takes the whole
pid namespace with it, so nothing the candidate started survives to touch a
later world.

usage (by the oracle, as root): cand_exec.py CWD -- CMD [ARG ...]
env: VCQ_CAND_UID, VCQ_CAND_GID, VCQ_HIDE (colon-separated directories to cover)
"""

import os
import stat
import sys


def main() -> None:
    argv = sys.argv[1:]
    if len(argv) < 3 or argv[1] != "--":
        sys.exit("usage: cand_exec.py CWD -- CMD [ARG ...]")
    cwd, cmd = os.path.abspath(argv[0]), argv[2:]
    uid, gid = int(os.environ["VCQ_CAND_UID"]), int(os.environ["VCQ_CAND_GID"])
    hide = [d for d in os.environ.get("VCQ_HIDE", "").split(":") if d]
    # Hand the world to the candidate without following anything inside it.
    for dirpath, dirs, files in os.walk(cwd, followlinks=False):
        os.lchown(dirpath, uid, gid)
        for n in dirs + files:
            os.lchown(os.path.join(dirpath, n), uid, gid)
    parent = os.path.dirname(cwd)
    os.chmod(parent, stat.S_IRWXU | stat.S_IXGRP | stat.S_IXOTH)  # traversable for this run only
    cover = " ".join(f'mount -t tmpfs -o mode=700 tmpfs "{d}";' for d in hide)
    script = (
        f'{cover} cd "$0" || exit 125; setpriv --reuid={uid} --regid={gid} --clear-groups '
        '--inh-caps=-all --bounding-set=-all --no-new-privs "$@"; exit $?'
    )
    # The candidate must not be the namespace's pid 1: init ignores signals it has
    # no handler for, so a crash by signal would be silently survived.
    os.chdir(cwd)
    os.execvp(
        "unshare",
        [
            "unshare", "-m", "-p", "-f", "--kill-child", "--mount-proc",
            "--propagation", "private", "sh", "-c", script, cwd, *cmd,
        ],
    )  # fmt: skip


if __name__ == "__main__":
    main()
