"""Validate the game runner's terminal evidence before accepting any level."""

import hashlib
import json


def session_digest(folder):
    files = ("profile.json", "runner.py", "index.html", "log.jsonl", "record.json")
    hashes = [hashlib.sha256((folder / name).read_bytes()).digest() for name in files]
    return hashlib.sha256(b"".join(hashes)).hexdigest()


def check_log(folder, *, pilot=False):
    events = [json.loads(line) for line in (folder / "log.jsonl").read_text().splitlines()]
    if not any(e.get("frames", 0) > 0 for e in events) or not any(
        e["kind"] == "event" for e in events
    ):
        raise RuntimeError("No recorded frames or input")
    if any(e["kind"] == "event_error" for e in events):
        raise RuntimeError("Browser input failed")
    if not pilot and (
        events[-1]["kind"] != "end"
        or events[-1]["saved"] != 1
        or len(json.loads((folder / "record.json").read_bytes())) != 1
    ):
        raise RuntimeError("Incomplete game session")


def failure_streak(previous, result):
    """Back off after consecutive failed runs without commands."""
    from .provider_errors import exhausted

    if exhausted(getattr(result, "error", None) or ""):
        raise RuntimeError("No credits remaining")
    if result is None or (result.status == "error" and not result.commands):
        return previous + 1
    return 0
