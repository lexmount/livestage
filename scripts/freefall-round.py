"""Run the pinned Freefall cohort in two independent lanes. No automatic score retries."""

import argparse
import csv
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from time import sleep as backoff

from livestage.freefall_profile import LIVE_ROUTES, LUNA
from livestage.provider_errors import exhausted

HERE = Path(__file__).resolve().parent
DESKTOP = HERE / "desktop"


def activity(out, state):
    task = state["task"] or ""
    if state["phase"] != "running":
        return {}
    if task.startswith("ubuntu-"):
        key = task.removeprefix("ubuntu-")
        log = out / "logs" / (task + ".log")
        phase = "guest setup"
        if log.exists():
            with log.open("rb") as stream:
                stream.seek(state.get("start_byte", 0))
                for line in stream:
                    words = line.split()
                    if len(words) >= 2 and words[0] == key.encode():
                        if words[1] == b"grading":
                            phase = "grading"
                        elif words[1] == b"ready" or words[1].isdigit():
                            phase = "acting"
        return dict(
            stage=phase, saved=sum(1 for _ in (out / "ubuntu/freefall").glob("*/result.json"))
        )
    if task == "game":
        log = out / "game/log.jsonl"
        if not log.exists():
            return {}
        with log.open("rb") as f:
            f.seek(max(0, log.stat().st_size - 32768))
            for line in reversed(f.readlines()):
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if (
                    isinstance(entry, dict)
                    and entry.get("kind") == "page"
                    and isinstance(entry.get("s"), list)
                    and len(entry["s"]) >= 3
                ):
                    return {
                        "frames": entry.get("frames"),
                        "game_clock": entry["s"][2],
                        "session": entry.get("run"),
                    }
        return {}
    pattern = {
        "web": "web/*/*.json",
        "mac": "mac/*/freefall/*.json",
        "actions": "*/freefall/*.json",
        "audio": "audio/*/cache/*.json",
    }.get(state["lane"])
    return {"saved": sum(1 for _ in out.glob(pattern))} if pattern else {}


@contextmanager
def progress(out, lane, interval=30):
    """One status file per process. Never copy raw model or task content."""
    status = out / f"{lane}-{os.getpid()}.json"
    stopped = threading.Event()
    start = time.monotonic()
    state = {"phase": "waiting for lock", "task": None, "lane": lane}
    mutex = threading.Lock()

    def publish(**updates):
        with mutex:
            state.update(updates)
            record = dict(
                state,
                lane=lane,
                pid=os.getpid(),
                updated=int(time.time()),
                seconds=int(time.monotonic() - start),
            )
            record.update(activity(out, state))
            temp = status.with_suffix(".tmp")
            temp.write_text(json.dumps(record))
            temp.replace(status)
            print(json.dumps(record), flush=True)

    def tick():
        while not stopped.wait(interval):
            publish()

    publish()
    thread = threading.Thread(target=tick, daemon=True)
    thread.start()
    try:
        yield publish
    finally:
        stopped.set()
        thread.join()
        if state["phase"] not in ("complete", "incomplete"):
            publish(phase="interrupted", exit_code=1)


def child(command, *, timeout, activity_path=None, idle_timeout=None, **options):
    # A timed-out driver must not leave a second client acting in the next trial.
    with subprocess.Popen(command, start_new_session=True, **options) as proc:
        try:
            if not idle_timeout:
                return proc.wait(timeout=timeout)
            # Only worker output counts. A healthy reporting thread can outlive a stuck driver.
            deadline = time.monotonic() + timeout
            last_change = time.monotonic()
            stamp = None
            while True:
                now = time.monotonic()
                try:
                    current = activity_path.stat().st_mtime_ns
                except FileNotFoundError:
                    current = None
                if current != stamp:
                    stamp, last_change = current, now
                remaining = min(deadline, last_change + idle_timeout) - now
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(
                        command, idle_timeout if now < deadline else timeout
                    )
                try:
                    return proc.wait(timeout=min(10, remaining))
                except subprocess.TimeoutExpired:
                    continue
        except BaseException:
            try:
                os.killpg(proc.pid, signal.SIGINT)
                try:
                    proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    pass
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise


def run(out, name, command, *, env=None, retry=False, receipt=None, report=None):
    folder = out / "logs"
    folder.mkdir(exist_ok=True, parents=True)
    delays = (0, 90, 300, 900, 1800) if retry else (0,)
    cache = out / name
    if name in {"typed", "spoken"}:
        cache = out / "web" / ("audio" if name == "spoken" else name)
    elif name.endswith("_interruption"):
        cache = out / "audio" / name / "cache"
    if receipt and name != "game":
        delays = (0, 30)
    i = 0
    while i < len(delays):
        delay = delays[i]
        before = sum(1 for _ in cache.rglob("*.json")) if retry else 0
        if report:
            report(
                task=name + "-" + command[-1] if name in {"cekura", "fdb"} else name,
                phase="retry delay" if delay else "preparing",
                attempt=i + 1,
            )
        backoff(delay)
        if shutil.disk_usage(out).free < 1024**3:
            raise OSError("Low disk space")
        print(time.strftime("%F %T"), name, i, flush=True)
        with (folder / (name + ".log")).open("ab+") as log:
            log.seek(0, 2)
            pos = log.tell()
            if report:
                report(
                    phase="checking saved result" if receipt and receipt.exists() else "running",
                    start_byte=pos,
                )
            limits = {}
            timeout = 18000
            if name.startswith("ubuntu-"):
                timeout = 10800  # multi-phase guests and official compute graders
            elif receipt and name != "game":
                timeout = 900
            elif name == "game":
                limits = dict(activity_path=out / "game/log.jsonl", idle_timeout=300)
            elif name in {"cekura", "fdb"}:
                timeout = 300
            elif retry:
                limits = dict(activity_path=cache, idle_timeout=900)
            try:
                rc = child(
                    command,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    env=env,
                    timeout=timeout,
                    **limits,
                )
            except subprocess.TimeoutExpired as exc:
                print("Deadline exceeded", name, exc.timeout, flush=True)
                return False
            if not rc:
                if receipt and not receipt.is_file():
                    print("Missing result", name, flush=True)
                    return False
                return True
            if receipt and receipt.exists():
                return False
            log.seek(pos)
            error = log.read().lower()
        if exhausted(error.decode("utf-8", errors="replace")):
            raise RuntimeError("Provider has no credits remaining. Resume after funding.")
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
                b"timeouterror",
                b"freefall planner request failed",
                b"returned non-zero exit status 56",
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
            out,
            key,
            job + cmd + ["--ssh", args.ssh],
            env=dict(os.environ, LIVESTAGE_CASE=key),
            receipt=dest / "freefall" / (key + ".json"),
            report=getattr(args, "report", None),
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
    common = [
        "freefall",
        "--seconds",
        str(getattr(args, "seconds", 3600)),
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
    keys = [f"{n:03}" for n in range(1, 109)]
    cases = getattr(args, "case", None) or keys
    if len(set(cases)) != len(cases) or not set(cases) <= set(keys):
        raise ValueError("Unknown or duplicate Ubuntu task")
    consecutive = 0
    for key in cases:
        opts = [] if key == "050" else ["--live", args.ffmpeg]
        if opts and getattr(args, "record_video", False):
            opts.append("--record-video")
        if not run(
            out,
            "ubuntu-" + key,
            base + [key] + common + opts,
            receipt=out / "ubuntu/freefall" / key / "result.json",
            report=getattr(args, "report", None),
        ):
            complete = False
            consecutive += 1
            if consecutive >= 3:
                return False
        else:
            consecutive = 0
    return complete


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("lane", choices=("audio", "web", "actions", "game", "mac", "ubuntu"))
    p.add_argument("inputs", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--worker", type=Path, required=True)
    p.add_argument("--record-video", action="store_true")
    for key in ("tart", "machines", "ssh", "plan", "judge", "ffmpeg", "checkout"):
        p.add_argument("--" + key, type=Path)
    for key in ("host", "base", "office"):
        p.add_argument("--" + key)
    p.add_argument(
        "--case", action="append", help="Select a macOSWorld UUID or OSWorld ID (repeatable)"
    )
    p.add_argument("--route", choices=LIVE_ROUTES)
    p.add_argument("--seconds", choices=(600, 1800, 3600), type=int)
    a = p.parse_args()
    if a.seconds is None and a.lane == "ubuntu":
        a.seconds = 3600
    if a.seconds is not None and a.lane != "ubuntu":
        p.error("--seconds only applies to Ubuntu")
    if a.route and a.lane not in ("audio", "actions"):
        p.error("--route is for audio and actions only")
    if a.case and a.lane not in ("mac", "ubuntu"):
        p.error("--case only applies to mac or ubuntu")
    required = {"mac": "tart machines ssh base office", "ubuntu": "host plan judge ffmpeg checkout"}
    for key in required.get(a.lane, "").split():
        if not getattr(a, key):
            p.error("Missing --" + key)
    os.umask(0o077)
    root, out = a.inputs, a.out
    out.mkdir(parents=True, exist_ok=True)
    # Freefall Brain takes its own acting lock even when all input goes to a VM.
    # Queue locally before booting guests. Separate hosts have separate locks.
    lock = out / "audio.lock"
    if a.lane != "audio":
        directory = Path.home() / ".cache" / "livestage"
        directory.mkdir(parents=True, exist_ok=True)
        lock = directory / "freefall-desktop.lock"
    ctl = [sys.executable, "-I", "-m"]
    w = ["--worker", a.worker]
    from livestage.freefall_profile import REALTIME

    live = w + ["--route", a.route or REALTIME]
    with progress(out, a.lane) as report, lock.open("a") as guard:
        deadline = time.monotonic() + 24 * 3600
        while True:
            try:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Desktop busy after 24 hours") from None
                time.sleep(2)
        a.report = report
        report(phase="starting")
        from livestage.worker import code_id

        installed = subprocess.check_output(
            [a.worker, "-I", "-c", "from livestage.worker import code_id;print(code_id())"],
            text=True,
            timeout=30,
        ).strip()
        if installed != code_id():
            raise ValueError(
                "Install the controller and worker from the same revision before running"
            )

        if a.lane in ("ubuntu", "mac", "game"):
            # A separately launched Freefall app does not take the suite lock.
            # Check the product lock before starting a costly VM or timed game.
            report(phase="checking Freefall lock")
            subprocess.run(
                [
                    a.worker,
                    "-I",
                    "-c",
                    "from freefall.safety.acting import acting\nwith acting(): pass",
                ],
                check=True,
                timeout=30,
            )
        result = execute(a, root, out, ctl, w, live)
        report(phase="complete" if result else "incomplete", exit_code=0 if result else 1)
        return result


def execute(a, root, out, ctl, w, live):
    if a.lane == "mac":
        return mac(a)
    if a.lane == "ubuntu":
        return ubuntu(a)
    if a.lane == "game":
        dest = out / "game"
        if dest.exists():
            raise FileExistsError("Review existing timed game session before restarting")
        if a.record_video and shutil.disk_usage(out).free < 3 * 1024**3:
            raise OSError("Game recording needs at least 3 GiB free")
        a.report(phase="running", task="game")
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
                *(["--record-video"] if a.record_video else []),
                "--tokens",
                "4096",
            ],
            receipt=dest / "completed.sha256",
            report=a.report,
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
                if run(out, suite, cmd, retry=True, report=a.report):
                    consecutive = 0
                else:
                    missing.append((suite, cmd))
                    consecutive += 1
                    if consecutive >= 3:
                        return False
        # An incomplete live connection has no committed trial. Retry only gaps.
        return all([run(out, suite, cmd, retry=True, report=a.report) for suite, cmd in missing])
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
    return all([run(out, name, cmd, retry=True, report=a.report) for name, cmd in jobs])


def terminate(signum, frame):
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, terminate)
    sys.exit(0 if main() else 1)
