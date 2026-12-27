"""Run the pinned Freefall cohort in two independent lanes. No automatic score retries."""

import argparse
import csv
import fcntl
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from livestage.freefall_profile import LIVE, LIVE_ROUTES, LUNA

HERE = Path(__file__).resolve().parent
DESKTOP = HERE / "desktop"


def run(out, name, command, *, env=None, retry=False):
    folder = out / "logs"
    folder.mkdir(exist_ok=True, parents=True)
    delays = (0, 90, 300, 900, 1800) if retry else (0,)
    cache = out / name
    if name in {"typed", "spoken"}:
        cache = out / "web" / ("audio" if name == "spoken" else name)
    elif name.endswith("_interruption"):
        cache = out / "audio" / name / "cache"
    i = 0
    while i < len(delays):
        delay = delays[i]
        before = sum(1 for _ in cache.rglob("*.json")) if retry else 0
        time.sleep(delay)
        if shutil.disk_usage(out).free < 1024**3:
            raise OSError("Low disk space")
        print(time.strftime("%F %T"), name, i, flush=True)
        with (folder / (name + ".log")).open("ab+") as log:
            log.seek(0, 2)
            pos = log.tell()
            rc = subprocess.call(command, stdout=log, stderr=subprocess.STDOUT, env=env)
            if not rc:
                return True
            log.seek(pos)
            error = log.read().lower()
        i = 1 if retry and sum(1 for _ in cache.rglob("*.json")) > before else i + 1
        if not any(
            k in error
            for k in (
                b"exceeded your current quota",
                b"rate_limit",
                b"429 too many requests",
                b"connectionclosederror",
                b"connection reset by peer",
                b"valueerror: invalid loopback frames",
            )
        ):
            break
    print("Incomplete", name, flush=True)
    return False


def selected(rows, cases):
    if not cases:
        return rows
    selected_ids = set(cases)
    subset = [row for row in rows if row["task_id"] in selected_ids]
    if len(subset) != len(cases) or len(selected_ids) != len(cases):
        raise ValueError("Unknown or duplicate macOSWorld task")
    return subset


def mac(args):
    out = args.out
    checkout = args.inputs / "macosworld"
    subprocess.run([sys.executable, "-I", DESKTOP / "inputs.py", checkout], check=True)
    with (DESKTOP / "tasks.csv").open() as f:
        rows = list(csv.DictReader(f))
    failed = []
    consecutive = 0
    for row in selected(rows, args.case):
        key, suite = row["task_id"], row["suite"]
        dest = out / "mac" / suite
        cmd = [
            args.worker,
            "-I",
            DESKTOP / "remote.py",
            checkout,
            dest,
            "freefall",
            "--suite",
            suite,
            "--case",
            key,
            "--official",
        ]
        if (dest / "freefall" / (key + ".json")).exists():
            subprocess.run(cmd + ["--offline"], check=True, stdout=subprocess.DEVNULL)
            continue
        mode = suite if suite in ("web", "feeds", "handoff") else None
        office = row["template"] == "workspace"
        if office and key.startswith(("beec16", "dd6491")):
            mode = "handoff"
        job = [sys.executable, "-I", DESKTOP / "fresh.py"]
        if mode:
            job.append("--" + mode)
        job += [args.tart, args.machines, args.office if office else args.base, args.ssh]
        if not run(
            out, key, job + cmd + ["--ssh", args.ssh], env=dict(os.environ, LIVESTAGE_CASE=key)
        ):
            failed.append(key)
            consecutive += 1
            if consecutive >= 3:
                break
        else:
            consecutive = 0
    return not failed


def ubuntu(args):
    out = args.out
    subprocess.run(["bash", HERE / "osworld-build.sh", out / "build"], check=True)
    common = [
        "freefall",
        "--launcher",
        out / "build/launcher",
        "--checkout",
        args.checkout,
        "--judge-python",
        args.judge,
        "--confirm-guest",
        "--official",
        "--tokens",
        "16384",
    ]
    base = [args.worker, "-I", HERE / "osworld-client.py", args.host, args.plan, out / "ubuntu"]
    complete = True
    for n in range(1, 109):
        key = f"{n:03}"
        opts = [] if key == "050" else ["--live", args.ffmpeg]
        if not run(out, "ubuntu-" + key, base + [key] + common + opts):
            complete = False
    return complete


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("lane", choices=("audio", "web", "actions", "game", "mac", "ubuntu"))
    p.add_argument("inputs", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--worker", type=Path, required=True)
    for key in ("tart", "machines", "ssh", "plan", "judge", "ffmpeg", "checkout"):
        p.add_argument("--" + key, type=Path)
    for key in ("host", "base", "office"):
        p.add_argument("--" + key)
    p.add_argument("--case", action="append", help="Select a macOSWorld task UUID (repeatable)")
    p.add_argument("--route", choices=LIVE_ROUTES)
    a = p.parse_args()
    if a.route and a.lane not in ("audio", "actions"):
        p.error("--route is for audio and actions only")
    if a.case and a.lane != "mac":
        p.error("--case only applies to mac")
    required = {"mac": "tart machines ssh base office", "ubuntu": "host plan judge ffmpeg checkout"}
    for key in required.get(a.lane, "").split():
        if not getattr(a, key):
            p.error("Missing --" + key)
    os.umask(0o077)
    root, out = a.inputs, a.out
    out.mkdir(parents=True, exist_ok=True)
    # Freefall serializes actions across the entire user account, even for
    # separate browser contexts and remote guests in different output roots.
    lock = out / "audio.lock"
    if a.lane != "audio":
        directory = Path.home() / ".cache" / "livestage"
        directory.mkdir(parents=True, exist_ok=True)
        lock = directory / "freefall-desktop.lock"
    ctl = [sys.executable, "-I", "-m"]
    w = ["--worker", a.worker]
    live = w + ["--route", a.route or LIVE]
    with lock.open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        if a.lane == "mac":
            return mac(a)
        if a.lane == "ubuntu":
            return ubuntu(a)
        if a.lane == "game":
            dest = out / "game"
            if dest.exists():
                raise FileExistsError("Review existing timed game session before restarting")
            return run(
                out,
                "game",
                [
                    a.worker,
                    "-I",
                    HERE / "freefall-games.py",
                    root / "game",
                    dest,
                    "--animated",
                    "--tokens",
                    "4096",
                ],
            )
        if a.lane == "actions":
            # A LiveAgent delegation can acquire the same desktop lock as a foreground task.
            from livestage.interruption import events, inventory

            missing = []
            consecutive = 0
            for suite, src, items in (
                ("cekura", "realtime-action", inventory()),
                ("fdb", "fdb", events()),
            ):
                base = (
                    ctl
                    + [
                        "livestage.interruption",
                        root / src,
                        out / suite,
                        "freefall",
                        "--suite",
                        suite,
                    ]
                    + live
                )
                for key in items:
                    cmd = base + ["--case", key]
                    if run(out, suite, cmd, retry=True):
                        consecutive = 0
                    else:
                        missing.append((suite, cmd))
                        consecutive += 1
                        if consecutive >= 3:
                            return False
            # An incomplete live connection has no committed trial. Retry only gaps.
            return all([run(out, suite, cmd, retry=True) for suite, cmd in missing])
        elif a.lane == "web":
            base = (
                ctl
                + [
                    "livestage.browser_live",
                    root / "mini",
                    out / "web",
                    "--official",
                    "--model",
                    LUNA,
                ]
                + w
            )
            jobs = [("typed", base), ("spoken", base + ["--audio", root / "wob"])]
        else:
            jobs = [
                (
                    suite,
                    ctl
                    + ["livestage.playback", "run", suite, out / "audio", "--audio", root / "fdb"]
                    + live,
                )
                for suite in ("user_interruption", "synthetic_user_interruption")
            ]
        return all([run(out, name, cmd, retry=True) for name, cmd in jobs])


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
