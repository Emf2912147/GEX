#!/usr/bin/env python3
"""preflight.py -- is this PC able to capture? Run first by schwab_capture_auto.bat.

Every check is something that has cost a session: pyarrow missing on the new PC
(2026-12-21), no DNS after a power cut (2026-12-01), the Docker container down.
It waits for the network, starts Docker and the container if they are stopped,
and otherwise only reports. Problems go to _GEX_PREFLIGHT_ATTENTION.txt, which
heal.py repeats in the morning check. Advisory: the capture runs either way.
"""
from __future__ import annotations

import importlib
import os
import shutil
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
FLAG = os.path.join(HERE, "_GEX_PREFLIGHT_ATTENTION.txt")
CONTAINER = "gex-trading-agent"
DOCKER_DESKTOP = r"C:\Program Files\Docker\Docker\Docker Desktop.exe"
MODULES = {"pandas": "pandas", "numpy": "numpy", "pyarrow": "pyarrow", "requests": "requests",
           "websocket": "websocket-client", "tzdata": "tzdata",
           # not used by the capture itself, but by jobs on this PC that failed
           # without them: sector_evening.py, and the EMF agent's open interest
           # for single stocks (PLTR, 2026-12-24)
           "yfinance": "yfinance", "tastytrade": "tastytrade==11.1.0"}
HOSTS = ["api.schwabapi.com", "api.tastyworks.com"]
MIN_FREE_GB = 2


def check_modules():
    missing = []
    for mod, pip_name in MODULES.items():
        try:
            importlib.import_module(mod)
        except Exception:
            missing.append(pip_name)
    return [f"Python packages missing: run  py -m pip install --user {' '.join(missing)}"] if missing else []


def check_dns(wait_s=180, step=15):
    end = time.time() + wait_s
    while True:
        bad = []
        for h in HOSTS:
            try:
                socket.getaddrinfo(h, 443)
            except OSError:
                bad.append(h)
        if not bad:
            return []
        if time.time() >= end:
            return [f"no DNS for {', '.join(bad)} after {wait_s}s"]
        print(f"preflight: no DNS for {', '.join(bad)}, waiting")
        time.sleep(step)


def check_disk():
    free = shutil.disk_usage(HERE).free / 1e9
    return [] if free >= MIN_FREE_GB else [f"only {free:.1f} GB free on the disk"]


def docker(*args, timeout=30):
    try:
        p = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "").strip()
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


def check_docker(wait_s=180, step=10):
    if docker("info")[0] != 0:
        if os.path.exists(DOCKER_DESKTOP):
            print("preflight: Docker is not running, starting it")
            try:
                subprocess.Popen([DOCKER_DESKTOP])
            except OSError:
                pass
        end = time.time() + wait_s
        while docker("info")[0] != 0:
            if time.time() >= end:
                return ["Docker is not running -- today's data comes from tastytrade only"]
            time.sleep(step)
    if docker("inspect", "-f", "{{.State.Running}}", CONTAINER)[1] != "true":
        print(f"preflight: container {CONTAINER} is stopped, starting it")
        docker("start", CONTAINER, timeout=60)
        time.sleep(5)
        if docker("inspect", "-f", "{{.State.Running}}", CONTAINER)[1] != "true":
            return [f"container {CONTAINER} will not start -- today's data comes from tastytrade only"]
    return []


def main():
    problems = []
    for fn in (check_modules, check_disk, check_dns, check_docker):
        try:
            problems += fn()
        except Exception as e:
            problems.append(f"{fn.__name__} could not run ({type(e).__name__}: {e})")
    if problems:
        with open(FLAG, "w", encoding="utf-8") as fh:
            fh.write(time.strftime("%Y-%m-%d %H:%M") + "  " + " | ".join(problems) + "\n")
        for p in problems:
            print("preflight: PROBLEM -- " + p)
        return 1
    if os.path.exists(FLAG):
        os.remove(FLAG)
    print("preflight: ok (packages, disk, DNS, Docker, container)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
