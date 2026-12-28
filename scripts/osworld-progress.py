"""Validate private traces and summarize only matched OSWorld scores."""

import argparse
import json
import os
from pathlib import Path
from statistics import fmean

from livestage.osworld import DIRECT_INTERFACE, numeric_score, pending


def compare(scores, ids):
    paired = [uid for uid in ids if all(uid in rows for rows in scores.values())]
    return dict(
        total=len(ids),
        completed={p: len(rows) for p, rows in scores.items()},
        paired=paired,
        mean={p: fmean(rows[uid] for uid in paired) for p, rows in scores.items()}
        if paired
        else None,
        missing={p: [uid for uid in ids if uid not in rows] for p, rows in scores.items()},
    )


def review(directory):
    """Return review cues only. Never invalidate a trial based on inactivity or a low score."""
    record = json.loads((directory / "result.json").read_bytes())
    trace = directory / record["trace"]
    steps = json.loads((trace / "steps.json").read_bytes())
    env = trace / "env.log"
    log = env.read_text(errors="replace").lower() if env.exists() else ""
    flags = []
    if not env.exists() or any(
        term in log
        for term in (
            "failed to",
            "timed out",
            "traceback",
            "connection refused",
            "not found",
            "exception:",
        )
    ):
        flags.append("setup_warning")
    if not record["actions"]:
        flags.append("no_actions")
    idle = max(0, round(record["seconds"] - (steps[-1][0] if steps else 0), 3))
    if record["status"] == "timeout" and idle >= 120:
        flags.append("idle_at_timeout")
    if record["status"] in (
        "message_limit",
        "output_limit",
        "unconfirmed",
        "denied",
        "unknown_focus",
        "policy_refusal",
    ):
        flags.append("limit_or_gate")
    if record["status"] in ("finish", "done") and record["score"] < 1:
        flags.append("incomplete_on_finish")
    composer = trace / "composer.jsonl"
    if composer.exists():
        states = [json.loads(line)[2] for line in composer.read_text().splitlines()]
        if "active" not in states:
            flags.append("session_not_observed")
        if states and states[-1] == "unknown":
            flags.append("session_state_lost")
    if record.get("blank_turns") or record["status"] == "empty_response":
        flags.append("blank_planner_turn")
    if record.get("decisions", {}).get("errors"):
        flags.append("decision_error")
    reasons = trace / "approval-reasons.jsonl"
    if reasons.exists():
        for line in reasons.read_text().splitlines():
            _, _, approved, forced = json.loads(line)
            reason = "forced_confirmation" if forced else "declined_confirmation"
            if not approved and reason not in flags:
                flags.append(reason)
    events = trace / "executor.jsonl"
    if events.exists() and any(json.loads(line)[2] for line in events.read_text().splitlines()):
        flags.append("unsupported_input")
    if record.get("interface") in {"direct-v1", "direct-v2", "direct-v3", DIRECT_INTERFACE}:
        commands = [c.split()[0] for _, c, _ in steps if not c.startswith("ask ")]
        delivered = [line.split()[1] for line in log.splitlines() if line.startswith("gui ")]
        if commands != delivered:
            flags.append("input_mismatch")
    phases = trace / "phases.json"
    if phases.exists():
        values = json.loads(phases.read_bytes())
        if (
            abs(sum(x["seconds"] for x in values) - record["seconds"]) > 0.001 * len(values)
            or values[-1]["status"] != record["status"]
        ):
            flags.append("phase_mismatch")
    return dict(
        score=record["score"],
        status=record["status"],
        actions=record["actions"],
        seconds=record["seconds"],
        idle_seconds=idle,
        flags=flags,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--require-complete", action="store_true")
    parser.add_argument("--review", action="store_true")
    parser.add_argument("--local", choices=("031", "032"), help="Inspect a local Freefall cohort")
    parser.add_argument("--skydive-only", action="store_true")
    args = parser.parse_args()
    if args.skydive_only and args.local:
        parser.error("Select one execution mode")
    plan = json.loads((args.output / "plan.json").read_bytes())
    root = args.output / args.local / "ubuntu" if args.local else args.output / "runs"
    if args.skydive_only:
        root = args.output / "skydive-live"
    ids = [f"{i:03}" for i in range(1, 109)]
    scores = {}
    products = (
        ("skydive",)
        if args.skydive_only
        else ("freefall",)
        if args.local
        else ("skydive", "freefall")
    )
    for p in products:
        missing = pending(
            plan, root, p, ids, confirm_guest=os.environ.get("OSWORLD_CONFIRM_GUEST") == "1"
        )
        scores[p] = {
            uid: numeric_score(json.loads((root / p / uid / "result.json").read_bytes()))
            for uid in ids
            if uid not in missing
        }
    if len(products) == 1:
        rows = scores[products[0]]
        report = dict(
            total=len(ids), completed=len(rows), missing=[i for i in ids if i not in rows]
        )
        if args.require_complete and report["missing"]:
            raise SystemExit(f"Incomplete OSWorld run ({len(rows)} tasks)")
    else:
        report = compare(scores, ids)
    if len(products) == 2 and args.require_complete and len(report["paired"]) != len(ids):
        raise SystemExit(f"Incomplete OSWorld run ({len(report['paired'])} matched tasks)")
    if args.review:
        report["review"] = {
            p: {uid: review(root / p / uid) for uid in values} for p, values in scores.items()
        }
    print(json.dumps(report, allow_nan=False))


if __name__ == "__main__":
    main()
