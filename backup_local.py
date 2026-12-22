#!/usr/bin/env python3
"""backup_local.py -- daily zip of what GitHub does not have.

The capture scripts (schwab_*, tastytrade_*, bats) and the daily pulls are kept out
of the public repo on purpose, which leaves this PC with the only copy. Writes to
C:\\GEX_Backups\\gex_local: one zip of the scripts (last 14 kept) and one per daily
pull (last 90 kept). Credentials and tokens are never included. Same disk as the
original: this protects against a bad edit or a deleted file, not a dead drive.
"""
from __future__ import annotations

import glob
import os
import re
import subprocess
import sys
import time
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
PULLS = os.path.join(HERE, "..", "PROJECTS", "gex-trading-agent")
DEST = os.environ.get("GEX_LOCAL_BACKUP", r"C:\GEX_Backups\gex_local")
CODE = (".py", ".bat", ".ps1")
SECRET = re.compile(r"token|secret|credential|password|\.env|_env", re.I)


def local_only():
    out = subprocess.run(["git", "ls-files", "--others", "--", "*.py", "*.bat", "*.ps1"], cwd=HERE,
                         capture_output=True, text=True, timeout=120).stdout.splitlines()
    return [f for f in out if "/" not in f and f.endswith(CODE) and not SECRET.search(f)]


def write_zip(path, items):
    tmp = path + ".tmp"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for src, name in items:
            z.write(src, name)
    with zipfile.ZipFile(tmp) as z:
        if z.testzip() is not None:
            raise OSError(f"{path}: zip did not verify")
    os.replace(tmp, path)


def prune(pattern, keep):
    for p in sorted(glob.glob(os.path.join(DEST, pattern)))[:-keep]:
        os.remove(p)


def main():
    os.makedirs(DEST, exist_ok=True)
    code = local_only()
    if code:
        write_zip(os.path.join(DEST, f"scripts_{time.strftime('%Y%m%d')}.zip"),
                  [(os.path.join(HERE, f), f) for f in code])
    n = 0
    for p in sorted(glob.glob(os.path.join(PULLS, "schwab_chains_*.json")))[-90:]:
        z = os.path.join(DEST, "pull_" + re.sub(r"\D", "", os.path.basename(p)) + ".zip")
        if os.path.getsize(p) and (not os.path.exists(z) or os.path.getmtime(z) < os.path.getmtime(p)):
            write_zip(z, [(p, os.path.basename(p))])
            n += 1
    prune("scripts_*.zip", 14)
    prune("pull_*.zip", 90)
    print(f"backup_local: {len(code)} script(s), {n} new pull(s) -> {DEST}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print(f"backup_local: failed ({type(e).__name__}: {e})")
        sys.exit(1)
