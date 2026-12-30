"""Validate a single-method result edition without adding it to paired rankings."""

import hashlib
import json
import re
from pathlib import Path
from statistics import mean

from . import games
from .browser_live import PIN
from .osworld import REVISION

SELECTION = set("013 038 044 052 015 048 001 076 090 033 009 095".split())
PILOT = {"002", "003", "004", "006"}
GAME_EDITION = "65546f57c08500d12788b7f61b1da8cfadb4291e2abfe0169812895d80ebf08d"


def bounded(value, maximum, *, integer=False):
    return (type(value) is int or (not integer and type(value) is float)) and 0 <= value <= maximum


def desktop(rows):
    if [r["task"] for r in rows] != [f"{i:03}" for i in range(1, 109)]:
        raise ValueError("Expected all 108 OSWorld tasks in order")
    for row in rows:
        uid = row["task"]
        group = "selection" if uid in SELECTION else "pilot" if uid in PILOT else "unseen"
        if (
            row["group"] != group
            or not bounded(row["score"], 1)
            or any(not bounded(row[k], 500, integer=True) for k in ("turns", "actions"))
            # The last cancellation receipt may arrive just after the deadline.
            or not bounded(row["seconds"], 1801)
            or not row["seconds"]
            or row["status"]
            not in {
                "asked",
                "done",
                "max_turns",
                "output_limit",
                "step_limit",
                "stopped",
                "timeout",
                "unconfirmed",
                "unverified",
            }
            or (row["seconds"] >= 1800) != (row["status"] == "timeout")
        ):
            raise ValueError(f"Invalid OSWorld outcome {uid}")

    def summary(group):
        return dict(
            total=len(group),
            mean=100 * mean(r["score"] for r in group),
            full=sum(r["score"] == 1 for r in group),
        )

    return dict(
        overall=summary(rows),
        selection=summary([r for r in rows if r["group"] == "selection"]),
        remaining=summary([r for r in rows if r["group"] != "selection"]),
        unseen=summary([r for r in rows if r["group"] == "unseen"]),
        timeouts=sum(r["status"] == "timeout" for r in rows),
        stopped=sum(r["status"] == "stopped" for r in rows),
    )


def typed(rows):
    ids = {
        line.split("\t")[0]
        for line in Path(__file__).with_name("miniwob.tsv").read_text().splitlines()
    }
    if (
        len(rows) != len(ids)
        or {r["id"] for r in rows} != ids
        or any(
            type(r["passed"]) is not bool or not re.fullmatch("[0-9a-f]{64}", r["sha256"])
            for r in rows
        )
    ):
        raise ValueError("Expected one graded text trial per MiniWoB task")
    return sum(r["passed"] for r in rows)


def game_totals(data):
    levels = data["levels"]
    if [r["game"] for r in levels] != [name for name, _ in games.GAMES]:
        raise ValueError("Missing or reordered Game Bench levels")
    clears = credit = 0
    for i, r in enumerate(levels, 1):
        if not bounded(r["far"], 1) or not bounded(r["sec"], games.limit(i)) or not r["sec"]:
            raise ValueError("Invalid game progress or duration")
        if r["state"] == "pass" and r["far"] == 1 and type(r["steps"]) is int and r["steps"] > 0:
            clears += 1
            credit += 200
        elif r["state"] == "timeout" and r["sec"] == games.limit(i):
            credit += round(r["far"] * 100)
        else:
            raise ValueError("Invalid game outcome")
    score = (credit + 5) // 10 / 10
    if type(data["passed"]) is not int or clears != data["passed"] or score != data["score"]:
        raise ValueError("Game Bench totals disagree with levels")
    return dict(passed=clears, score=score)


def snapshot(path):
    raw = path.read_bytes()
    data = json.loads(raw)
    osworld, mini, game = (data[k] for k in ("osworld", "typed", "game"))
    if (
        data["edition"] != "lex-freefall-single-1"
        or data["version"] != "1.0.0"
        or osworld["revision"] != REVISION
        or mini["suite"] != PIN
        or game["edition"] != GAME_EDITION
        or game["language"] != "en"
        or game["method"] != "lex-freefall"
        or not re.fullmatch("[0-9a-f]{64}", game["session"])
        or any(type(d["seed"]) is not int or d["seed"] != 1 for d in (mini, game))
    ):
        raise ValueError("Unknown standalone result edition")
    for study in (osworld, mini, game):
        prefix = "lex-openai/" if study is mini else ""
        if (
            study["version"] != "0.4.0"
            or study["planner"] != prefix + "gpt-6.1-terra"
            or study["decider"] != prefix + "gpt-6-luna"
        ):
            raise ValueError("Unexpected method profile")
    osworld["summary"] = desktop(osworld["trials"])
    mini["passed"] = typed(mini["trials"])
    game.update(game_totals(game))
    return dict(**data, sha256=hashlib.sha256(raw).hexdigest())
