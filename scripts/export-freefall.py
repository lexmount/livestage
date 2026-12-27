"""Export a complete, reviewed Freefall cohort without screenshots or task content."""

import argparse
import hashlib
import runpy
import json
from pathlib import Path

from harness.record_io import canonical_json_sha256, file_sha256

from livestage import cohort, interruption, osworld, osworld_results, playback
from livestage.comparison import FILES, REVIEWED, compare, inventory, validate
from livestage.desktop_evidence import WITHDRAWN
from livestage.freefall_profile import LUNA, REV, STT
from livestage.studies import Study

VOICE = "gemini-live:gemini-4-live"


def read(path):
    return json.loads(path.read_bytes())


def browser_revision():
    # Same ordered inputs as browser_live. Editing that module changes its own revision.
    return canonical_json_sha256(
        [
            file_sha256(Path(cohort.__file__).with_name(f))
            for f in (
                "Launcher.swift",
                "browser_trial.py",
                "freefall_profile.py",
                "browser_live.py",
                "miniwob.py",
                "batch.py",
                "worker.py",
            )
        ]
    )


def cached(path, profile, key, source, revision, reviewed=None):
    row = read(path)
    digest = row.pop("digest")
    validate(digest == canonical_json_sha256(row, allow_nan=False), "Changed capture")
    validate(
        row["binding"] == canonical_json_sha256([row["revision"], profile, key, source]),
        "Different input or profile",
    )
    validate(row["revision"] == revision or digest == reviewed, "Stale worker")
    return row["result"], digest


def web(root, study, approved):
    revision = browser_revision()
    audio = cohort.recordings()
    for key, row in inventory(study):
        arm, i = row["arm"], row["id"]
        spoken = arm == "audio"
        profile = dict(
            suite=cohort.PIN,
            model=LUNA,
            arm=arm,
            seed=1,
            zoom=1,
            provider="freefall-responses",
            css_zoom=1,
            device_scale_factor=2,
            freefall=REV,
            decider=LUNA,
            stt=STT if spoken else None,
            fps=4,
            max_tokens=600,
            max_turns=16,
            max_seconds=60,
        )
        source = audio[i] if spoken else study.data["html"][i]
        r, digest = cached(
            root / "web" / arm / (i + ".json"), profile, i, source, revision, approved.get(key)
        )
        validate(
            r["model"] == LUNA
            and r["id"] == i
            and r["arm"] == arm
            and r["reference"] == row["prompt"]
            and (spoken or r["task"] == r["reference"]),
            "Different MiniWoB++ task",
        )
        yield (
            key,
            dict(
                trace=digest, **{k: r[k] for k in ("raw", "done", "status", "elapsed_ms", "stt_ms")}
            ),
        )


def mac(roots, study, approved):
    build = runpy.run_path(str(Path(__file__).parent / "desktop/remote.py"))["build_profile"]
    for key, row in inventory(study):
        folder = Path("mac") / row["edition"].removesuffix("-1") / "freefall"
        candidates = [root / folder / (key + ".json") for root in roots]
        path = next(p for p in reversed(candidates) if p.exists())
        d = read(path)
        digest = d.pop("digest")
        validate(
            digest not in WITHDRAWN
            and digest
            == hashlib.sha256(json.dumps(d, sort_keys=True, allow_nan=False).encode()).hexdigest(),
            "Changed guest evidence",
        )
        cfg = d["profile"]
        validate(
            d["id"] == key
            and d["task"] == row["digest"]
            and cfg["product"] == "freefall"
            and cfg["version"] == REV + " " + LUNA
            and cfg["decider"] == LUNA
            and cfg["input"] == "guest-direct"
            and (cfg["fps"], cfg["max_tokens"], cfg["max_turns"], cfg["max_seconds"])
            == (4, 4096, 25, 100),
            "Different guest or task",
        )
        validate(
            cfg == build(folder.parts[1], "freefall", official=True) or approved.get(key) == digest,
            "Stale guest worker",
        )
        metrics = d["metrics"]
        validate(metrics["capture"]["kept"] > 0, "Missing Mac display")
        first = next((round(t * 1000) for t, cmd, _ in d["actions"] if cmd != "screen"), None)
        yield (
            key,
            dict(
                trace=digest,
                adapter=canonical_json_sha256(cfg["code"]),
                grade=d["score"],
                first_ms=first,
                status=d["status"],
                unsupported=metrics["unsupported"],
                declined=sum(not ok for _, ok in metrics["confirmations"]),
            ),
        )


def ubuntu(root, plan):
    folder = root / "ubuntu"
    validate(
        not osworld.pending(
            read(plan), folder, "freefall", osworld_results.IDS, confirm_guest=True
        ),
        "Incomplete OSWorld",
    )
    recovery = set()
    for key in osworld_results.IDS:
        path = folder / "freefall" / key
        d = read(path / "result.json")
        recovery.add("blank_turns" in d)
        validate(len(recovery) == 1, "Mixed OSWorld blank-turn policies")
        validate(
            d["freefall_revision"] == REV
            and d["platform"] == "linux"
            and d["display_mode"] == ("action_snapshots" if key == "050" else "live")
            and d["observations"]
            and all(o["kept"] > 0 for o in d["observations"]),
            "Missing OSWorld observations",
        )
        steps = read(path / d["trace"] / "steps.json")
        yield (
            key,
            dict(trace=canonical_json_sha256(d), trial=osworld_results.public_trial(d, steps)),
        )


def sound(root, study):
    manifest = playback.inventory()
    for key, row in inventory(study):
        data = read(root / "audio" / (key + ".json"))
        record = playback.score(key, data, manifest, route=VOICE)
        validate(row["sha"] == data["sha"], "Changed speech clip")
        record["detected"] = any(v > playback.CUTOFF for _, v, _ in data["frames"])
        yield key, record


def actions(root, study, suite, approved):
    profile, revision, _ = interruption.versions("freefall", suite, route=VOICE)
    for key, row in inventory(study):
        x, digest = cached(
            root / suite / "freefall" / (key + ".json"), profile, key, row["sha"], revision, approved.get(key)
        )
        validate(x["backend"] == VOICE and x["capture"]["kept"] > 0, "Different Live session")
        yield (
            key,
            dict(
                trace=digest,
                **{
                    k: x[k]
                    for k in (
                        "start",
                        "onset",
                        "duration",
                        "end",
                        "events",
                        "left_page_ms",
                        "audio_s",
                        "frames",
                        "tools",
                    )
                    if k in x
                },
            ),
        )


def game(root):
    path = root / "game"
    from livestage.game_session import check_log, session_digest

    check_log(path)
    digest = session_digest(path)
    receipt = path / "completed.sha256"
    # The reviewed seed-1 session predates completion receipts.
    validate(
        digest
        == (
            receipt.read_text()
            if receipt.exists()
            else "6fbd5b95306a09d3df229b5dca1a9af85954439d5fbd498267a47ad3b4f76168"
        ),
        "Unverified game session",
    )
    p = read(path / "profile.json")
    validate(
        p["freefall"] == REV
        and p["model"] == LUNA
        and p["decider"] == "openai:" + LUNA
        and p["suite"]
        == file_sha256(path / "index.html")
        == "65546f57c08500d12788b7f61b1da8cfadb4291e2abfe0169812895d80ebf08d"
        and p["adapter"]
        == file_sha256(path / "runner.py")
        == "a9a0724fdaf52ee5c24e9f1f1d06851df22bf71ea28b44a4149abea9bdbdd02f"
        and p["tokens"] == 4096
        and p["language"] == "zh"
        and not p["pilot"]
        and not p["replan_check"],
        "Wrong game profile",
    )
    (doc,) = read(path / "record.json")
    validate(
        doc["seed"] == 1
        and len(doc["levels"]) == 50
        and doc["passed"] == sum(level["state"] == "pass" for level in doc["levels"]),
        "Incomplete game",
    )
    for i, level in enumerate(doc["levels"], 1):
        yield str(i), dict(level=level, trace=canonical_json_sha256(level))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for key in ("site", "root", "plan", "output"):
        p.add_argument(key, type=Path)
    p.add_argument(
        "--mac-recovery",
        action="append",
        type=Path,
        default=[],
        help="Reviewed, disjoint guest repairs in chronological order",
    )
    p.add_argument("--voice", type=Path)
    a = p.parse_args()
    voice = a.voice or a.root
    result = dict(revision=REV, planner=LUNA, live=VOICE, studies={})
    # Only previously reviewed per-task digests qualify for historical compatibility.
    prior = a.site / "results/freefall-031.json"
    reviewed = {}
    if prior.exists():
        raw = prior.read_bytes()
        if hashlib.sha256(raw).hexdigest() == REVIEWED:
            reviewed = json.loads(raw)["studies"]
    for name in FILES:
        approved = {k: v["trace"] for k, v in reviewed.get(name, {}).get("records", {}).items()}
        study = Study((a.site / "results" / (name + ".json")).read_bytes())
        records = {
            "standalone": web(a.root, study, approved),
            "mac-desktop": mac([a.root, *a.mac_recovery], study, approved),
            "osworld-v21": ubuntu(a.root, a.plan),
            "actions": actions(voice, study, "cekura", approved),
            "fdb-action": actions(voice, study, "fdb", approved),
            "fdb-acoustic": sound(voice, study),
            "game-bench": game(a.root),
        }[name]
        section = dict(baseline=study.digest, records=dict(records))
        compare(study, section)
        result["studies"][name] = section
    with a.output.open("x") as stream:
        json.dump(result, stream, allow_nan=False, sort_keys=True)


if __name__ == "__main__":
    main()
