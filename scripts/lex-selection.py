"""Run the locked selection set in order and compare complete cohorts."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from statistics import mean

# With -I the installed package may predate this pinned runner snapshot.
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from livestage.lex_pilot import check_grade, fingerprint, protocol  # noqa: E402

POOL = json.loads((ROOT / "docs/next-run.json").read_bytes())["benchmarks"]["osworld-v21"][
    "selection"
]


def report(rows):
    groups = {}
    for candidate in ("B", "A"):
        trials = [r for r in rows if r["candidate"] == candidate]
        ids = [r["task"] for r in trials]
        if len(ids) != len(set(ids)) or not set(ids) <= set(POOL):
            raise ValueError("Duplicate or out-of-scope task")
        groups[candidate] = dict(
            n=len(trials),
            missing=[uid for uid in POOL if uid not in ids],
            mean=mean(r["score"] for r in trials) if trials else None,
            full_credit_rate=mean(int(r["score"] == 1) for r in trials) if trials else None,
            seconds=sum(r["seconds"] for r in trials),
            actions=sum(r["actions"] for r in trials),
            turns=sum(r["turns"] for r in trials),
            tokens=sum(r["tokens"] for r in trials),
        )
    winner = None
    if all(not g["missing"] for g in groups.values()):
        rank = {k: (v["mean"], v["full_credit_rate"]) for k, v in groups.items()}
        if rank["A"] != rank["B"]:
            winner = max(rank, key=rank.get)
    reuse = [r["key"] for r in rows if r["candidate"] == winner]
    return dict(
        selection=groups,
        winner=winner,
        reuse=reuse,
        remaining=108 - len(reuse),
        holdout={"size": 96, "completed": 0},
        trials=rows,
    )


def completed_turns(data, digest, attempts):
    # Freefall can cancel a pending plan before acting and retry the same turn.
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Turn evidence mismatch")
    finished = [json.loads(line)["turn"] for line in data.splitlines()]
    if len(finished) > 500 or any(not 1 <= n <= attempts for n in finished):
        raise ValueError("Invalid completed turn count")
    return len(finished)


def read_trial(host, location, candidate, uid, *, official_openai=False):
    path = Path(location)
    key = path.parents[2].name
    if len(key) != 64 or not all(ch in "0123456789abcdef" for ch in key):
        raise ValueError("Unexpected trial key")
    # Screenshots and action text stay on the host.
    remote = f"acttempo/osworld-v21/direct-pilot/lex040/results/{key}/freefall/{uid}/result.json"
    result = json.loads(
        subprocess.check_output(["ssh", "-T", "-o", "BatchMode=yes", host, "cat " + remote])
    )
    expected = protocol(ROOT, candidate, uid, official_openai=official_openai)
    config = result["protocol"]
    if (
        fingerprint(config) != key
        or any(config[k] != v for k, v in expected.items())
        or result["product"] != "lex-freefall"
        or result["id"] != uid
        or result["sha256"] != config["task_sha256"]
        or result["decision_failures"]
        or (config["live"] and not result.get("recordings"))
        or result["task_seconds"] != config["budget"]["seconds_per_task"]
        or result["task_turns"] != 500
        or result["actions"] > 500
        or sum(o["turns"] for o in result["observations"]) != result["turns"]
        or any(not 0 < o["kept"] <= o["grabs"] for o in result["observations"])
        or any(
            clip["sha256"] != result["evidence"].get(clip["file"])
            for clip in result.get("recordings", [])
        )
    ):
        raise ValueError("Trial does not match this worker and protocol")
    trace = result["trace"]
    if not re.fullmatch(r"tmp[a-z0-9_]+", trace):
        raise ValueError("Unexpected trial trace")
    grade = f"{remote.rsplit('/', 1)[0]}/{trace}/evaluation.json"
    check_grade(
        result, subprocess.check_output(["ssh", "-T", "-o", "BatchMode=yes", host, "cat " + grade])
    )
    turns = result["turns"]
    if "turns.jsonl" in result["evidence"]:
        log = f"{remote.rsplit('/', 1)[0]}/{trace}/turns.jsonl"
        data = subprocess.check_output(["ssh", "-T", "-o", "BatchMode=yes", host, "cat " + log])
        turns = completed_turns(data, result["evidence"]["turns.jsonl"], result["turns"])
    elif turns > 500:
        raise ValueError("Missing turn evidence")
    fields = ("score", "actions", "seconds", "status", "decisions", "observations")
    requests = result["requests"]
    usage = {}
    for request in requests:
        stats = usage.setdefault(request["model"], dict(calls=0, input=0, cached=0, output=0))
        raw = request.get("usage", {})
        stats["calls"] += 1
        stats["input"] += raw.get("input_tokens", raw.get("prompt_tokens", 0))
        stats["cached"] += raw.get(
            "input_tokens_details", raw.get("prompt_tokens_details", {})
        ).get("cached_tokens", 0)
        stats["output"] += raw.get("output_tokens", raw.get("completion_tokens", 0))
    return dict(
        candidate=candidate,
        task=uid,
        key=key,
        turns=turns,
        planning_attempts=result["turns"],
        **{k: result[k] for k in fields},
        tokens=sum(r.get("usage", {}).get("total_tokens", 0) for r in requests),
        usage=usage,
        missing_usage=sum("usage" not in r for r in requests),
        retries=sum(len(r.get("retries", [])) for r in requests),
        roles=sorted({r["role"] for r in requests}),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--pairs", type=int, choices=range(1, len(POOL) + 1), default=1)
    parser.add_argument("--start-pair", type=int, default=1, help="First pair, numbered from 1")
    parser.add_argument("--official-openai", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.start_pair <= args.pairs:
        parser.error("Start pair must be within the requested selection")
    if args.host.startswith("-"):
        parser.error("Invalid host")
    os.umask(0o077)
    args.output.mkdir(parents=True, exist_ok=True)
    rows = []
    for uid in POOL[args.start_pair - 1 : args.pairs]:
        for candidate in ("B", "A"):
            log = args.output / f"{candidate}-{uid}.log"
            with log.open("a") as stream:
                print("Starting", candidate, uid, flush=True)
                # ExitOnForwardFailure aborts before the remote worker starts.
                # A new controller chooses a fresh loopback port.
                for _ in range(3):
                    run = subprocess.Popen(
                        [
                            sys.executable,
                            "-I",
                            str(ROOT / "scripts/lex-pilot.py"),
                            candidate,
                            uid,
                            "--host",
                            args.host,
                            *(["--official-openai"] if args.official_openai else []),
                        ],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                    )
                    location = None
                    port_busy = False
                    with run, run.stdout:
                        for line in run.stdout:
                            print(line, file=stream, end="", flush=True)
                            if line.startswith(
                                "Error: remote port forwarding failed for listen port "
                            ):
                                port_busy = True
                            if line.startswith(("Saved ", "Reused ")):
                                location = line.split()[1]
                    if not port_busy or location or not run.returncode:
                        break
            if run.returncode or not location:
                raise SystemExit(f"Trial interrupted. See {log}")
            row = read_trial(
                args.host, location, candidate, uid, official_openai=args.official_openai
            )
            print(row, flush=True)
            rows.append(row)
            tmp = args.output / "summary.tmp"
            tmp.write_text(json.dumps(report(rows), indent=2) + "\n")
            tmp.replace(args.output / "summary.json")


if __name__ == "__main__":
    main()
