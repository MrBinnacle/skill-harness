"""Copy a subject-written tree without following anything the subject planted.

Copies directories and regular files only. A symbolic link, a FIFO, a socket,
a device or a hard-linked file is not copied: it is listed as rejected, and the
epoch that produced it is inadmissible. Files are opened with O_NOFOLLOW, and
each entry is examined with lstat, so a link is never resolved, in this
namespace or any other.

epoch.py runs this as the subject's own unprivileged user, so the first copy
out of the workspace can read nothing the subject itself could not.

usage: python3 safe_copy.py SRC DST [--skip NAME ...]
prints one JSON line: {"files": N, "rejected": [{"path":..., "kind":...}]}
"""

import json
import os
import stat
import sys
from pathlib import Path


def _kind(mode: int) -> str:
    for test, name in (
        (stat.S_ISLNK, "symlink"),
        (stat.S_ISFIFO, "fifo"),
        (stat.S_ISSOCK, "socket"),
        (stat.S_ISCHR, "char-device"),
        (stat.S_ISBLK, "block-device"),
    ):
        if test(mode):
            return name
    return "other"


def copy(src: Path, dst: Path, skip: frozenset[str] = frozenset()) -> dict:
    rejected, files = [], 0
    dst.mkdir(parents=True, exist_ok=False)

    def walk(s: Path, d: Path, rel: str) -> None:
        nonlocal files
        with os.scandir(s) as it:
            entries = sorted(it, key=lambda e: e.name)
        for e in entries:
            r = f"{rel}{e.name}"
            if not rel and e.name in skip:
                continue
            st = os.lstat(e.path)
            if stat.S_ISDIR(st.st_mode):
                (d / e.name).mkdir()
                walk(Path(e.path), d / e.name, r + "/")
            elif stat.S_ISREG(st.st_mode):
                if st.st_nlink > 1:
                    rejected.append({"path": r, "kind": "hardlink"})
                    continue
                fd = os.open(e.path, os.O_RDONLY | os.O_NOFOLLOW)
                try:
                    with os.fdopen(fd, "rb") as fi, open(d / e.name, "xb") as fo:
                        fd = -1
                        while chunk := fi.read(1 << 20):
                            fo.write(chunk)
                finally:
                    if fd >= 0:
                        os.close(fd)
                os.chmod(d / e.name, stat.S_IMODE(st.st_mode) & 0o755)
                files += 1
            else:
                rejected.append({"path": r, "kind": _kind(st.st_mode)})

    walk(src, dst, "")
    return {"files": files, "rejected": rejected}


def main() -> None:
    args = sys.argv[1:]
    skip = frozenset(args[args.index("--skip") + 1 :]) if "--skip" in args else frozenset()
    print(json.dumps(copy(Path(args[0]), Path(args[1]), skip)))


if __name__ == "__main__":
    main()
