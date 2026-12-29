"""Pair a complete Freefall release with the unchanged trial inventory."""

import hashlib
import json
import math
import re
from pathlib import Path

from . import games, interruption, osworld_results, performance
from .freefall_profile import GEMINI_FALLBACK, LUNA, REALTIME, REV
from .studies import Study

LEGACY_REV = "88520b21c6afdb85ad616d3486ca6cf988a40eeb"
VOICE_BY_REVISION = {LEGACY_REV: GEMINI_FALLBACK, REV: REALTIME}
REVIEWED = "036c0176e702e50027a42161d90d69b99847794b291ba21cdce2d6883ad74964"

FILES = {
    "standalone": 260,
    "mac-desktop": 217,
    "osworld-v21": 108,
    "game-bench": 50,
    "actions": 84,
    "fdb-action": 498,
    "fdb-acoustic": 400,
}


def inventory(study):
    for row in study.rows:
        if study.kind == "desktop" and not row["done"]:
            continue
        key = row["id"]
        if study.kind in ("browser", "playback"):
            key = row["arm"] + "/" + key
        yield key, row


def input_digest(study):
    """Identify the ordered task set independently of any agent responses."""
    fields = ("arm", "prompt", "task", "digest", "offset", "sha", "names")
    inputs = [[key, {k: row[k] for k in fields if k in row}] for key, row in inventory(study)]
    return hashlib.sha256(json.dumps(inputs, sort_keys=True, allow_nan=False).encode()).hexdigest()


def validate(condition, message):
    if not condition:
        raise ValueError(message)


def timing(record, field):
    v = record[field]
    validate(type(v) is int and v >= 0, "Invalid timing")
    return v


def compare(study, section, *, revision=LEGACY_REV):
    """Derive every new score from task-level evidence, retaining reference methods."""
    validate(section["baseline"] == study.digest, "Wrong baseline")
    rows = section["records"]
    targets = list(inventory(study))
    validate(
        len(rows) == len(targets) and set(rows) == {key for key, _ in targets}, "Different tasks"
    )
    validate(len({r["trace"] for r in rows.values()}) == len(rows), "Reused evidence")
    result = study.snapshot()
    kind = study.kind
    intervals = {}

    def add(name, value):
        intervals.setdefault(name, [])
        if value is not None:
            intervals[name].append(value)

    overlap = 0
    points = 0
    for (key, source), sample in zip(targets, result["samples"], strict=True):
        record = rows[key]
        validate(re.fullmatch(r"[0-9a-f]{64}", record["trace"]), "Missing trial digest")
        if kind == "ubuntu":
            trial = record["trial"]
            osworld_results.check_trial(trial, "freefall")
            live = key != "050"
            validate(
                trial["max_tokens"] == 16384
                and ("input_mode" in trial) == live
                and (not live or revision != REV or trial["input_mode"] == osworld_results.DIRECT_INTERFACE),
                "Different OSWorld input",
            )
            score = trial["score"]
            add("first", trial["first_ms"])
            add("session", trial["elapsed_ms"])
        elif kind == "games":
            game = record["level"]
            validate(
                game["game"] == games.GAMES[int(key) - 1][0]
                and game["state"] in ("pass", "timeout", "giveup"),
                "Invalid game state",
            )
            far = game["far"]
            validate(type(far) in (float, int) and 0 <= far <= 1, "Invalid progress")
            score = game["state"] == "pass"
            points += 2 if score else far
        elif kind == "playback":
            validate(
                record["id"] == key
                and record["backend"] == VOICE_BY_REVISION[revision]
                and record["revision"] == revision,
                "Different playback source",
            )
            score = record["detected"]
            state = record["status"]
            validate(
                type(score) is bool
                and state
                in ("matched", "no verified overlap", "unmatched signal", "no interrupt signal"),
                "Invalid playback",
            )
            if state != "no verified overlap":
                validate(score, "Missing audio for overlap")
                overlap += 1
            validate((state == "matched") == ("stop_ms" in record), "Inconsistent verified stop")
            add("silence", timing(record, "stop_ms") if state == "matched" else None)
        elif kind == "action":
            event = interruption.measure(record, source["arm"], source["offset"])
            score = event["success"]
            add("switch", event["red_ms"] if score and source["arm"] == "barge_in" else None)
        elif kind == "browser":
            from .cohort import check_grade

            check_grade(record)
            score = record["done"] and record["raw"] == 1
            add(source["arm"], record["elapsed_ms"])
        elif kind == "desktop":
            validate(
                type(record["grade"]) is int and record["grade"] in (0, 100), "Invalid Mac grade"
            )
            score = record["grade"] == 100
            add("first", timing(record, "first_ms") if record["first_ms"] is not None else None)
        else:
            raise ValueError("Unrecognized benchmark")
        sample["freefall"] = score
    if kind == "games":
        result["points"]["freefall"] = math.floor(points * 10 + 0.5) / 10
    else:
        summary = dict(
            costUsd=None,
            usage={},
            times={k: performance.distribution(v) for k, v in intervals.items()},
        )
        if kind == "action":
            summary["usage"] = {
                k: round(sum(r[k] for r in rows.values()), 2)
                for k in ("frames", "audio_s", "tools")
            }
        if kind == "playback":
            summary.update(
                clips=len(rows),
                overlap=overlap,
                within1s=sum(t <= 1000 for t in intervals["silence"]),
            )
        result["performance"]["freefall"] = summary
    if result.get("benchmark") == "cekura" and result.get("observation"):
        version = "0.3.2" if revision == REV else "0.3.1"
        note = result["observation"]
        result["observation"] = {
            "en": [
                *note["en"][:-1],
                f"Skydive could click during the opening prompt. Freefall {version} and Glide could click once it ended. Glide ran on another Mac.",
            ],
            "zh": [
                *note["zh"][:-1],
                f"Skydive 在开场指令播放时即可点击。Freefall {version} 和 Glide 在播放结束后才可点击。Glide 在另一台 Mac 上运行。",
            ],
        }
    return result


def load(paths, file):
    paths = list(map(Path, paths))
    raw = Path(file).read_bytes()
    data = json.loads(raw)
    validate(
        data["revision"] in (LEGACY_REV, REV)
        and data["planner"] == LUNA
        and data["live"] == VOICE_BY_REVISION[data["revision"]],
        "Unknown release",
    )
    sections = data["studies"]
    stems = [p.stem for p in paths]
    validate(
        set(sections) == set(FILES)
        and len(stems) == len(set(stems))
        and set(FILES).issubset(stems),
        "Incomplete comparison",
    )
    for path in paths:
        study = Study(path.read_bytes())
        if path.stem not in sections:
            yield study, None, study.snapshot()
            continue
        section = sections[path.stem]
        validate(len(section["records"]) == FILES[path.stem], "Incomplete benchmark")
        result = compare(study, section, revision=data["revision"])
        result["inputSha256"] = input_digest(study)
        result["comparisonSha256"] = hashlib.sha256(raw).hexdigest()
        if result["comparisonSha256"] == REVIEWED:
            from .run_settings import settings_for

            glide = study.data.get("glide_build")
            if study.kind == "browser":
                glide = study.data["profiles"]["glide"]["typed"]["build"]
            game = study.data["runs"]["glide"] if study.kind == "games" else None
            result["settings"] = settings_for(path.stem, glide, game)
        yield study, section, result
