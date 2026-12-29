"""Exercise the installed CLI from an empty, offline working directory."""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

from livestage.playback import inventory

with tempfile.TemporaryDirectory() as tmp:
    suite = "synthetic_user_interruption"
    folder = Path(tmp) / suite
    folder.mkdir()
    key = suite + "/2"
    sha, start = inventory()[key]
    row = dict(
        id=key,
        sha=sha,
        seconds=15,
        maxLag=0.01,
        responses=[[start + 0.29, "interrupted"]],
        frames=[[i / 100, 0.1 if i / 100 < start + 0.3 else 0, ""] for i in range(1800)],
    )
    path = folder / "2.json"

    def check(*args):
        return subprocess.run(
            [sys.executable, "-I", "-m", "livestage.playback", "score", suite, tmp, *args],
            cwd=tmp,
            env={"PATH": tmp, "HOME": tmp},
            capture_output=True,
            text=True,
            timeout=30,
        )

    path.write_text(json.dumps(row))
    result = check("--ids", "2")
    if result.returncode or json.loads(result.stdout)["matched"] != 1:
        raise RuntimeError(result.stderr)
    if not check().returncode:
        raise RuntimeError("partial cohort accepted")
    from livestage.freefall_profile import DUPLEX, LIVE, REV

    live = dict(row, backend=LIVE, revision=REV)
    path.write_text(json.dumps(live))
    if check("--ids", "2", "--route", LIVE).returncode:
        raise RuntimeError("Matching Live recording failed offline")
    if not check("--ids", "2", "--route", DUPLEX).returncode or not check("--ids", "2").returncode:
        raise RuntimeError("Live recording accepted under a different profile")
    for other in (
        {"backend": DUPLEX, "revision": REV},
        {"backend": LIVE, "revision": "old"},
        {"backend": LIVE},
        {"revision": REV},
        {},
    ):
        second = dict(row, id=suite + "/1", sha=inventory()[suite + "/1"][0], **other)
        (folder / "1.json").write_text(json.dumps(second))
        if not check("--ids", "1", "2", "--route", LIVE).returncode:
            raise RuntimeError("Mixed playback profiles accepted")
    row["sha"] = "0" * 64
    path.write_text(json.dumps(row))
    if not check("--ids", "2").returncode:
        raise RuntimeError("changed recording accepted")

    import os
    from unittest.mock import patch

    from livestage.worker import device_lock, invoke

    for tool in (
        "freefall-games.py",
        "freefall-round.py",
        "lex-pilot.py",
        "lex-selection.py",
        "export-freefall.py",
        "osworld-fetch.py",
        "osworld-client.py",
        "osworld-batch.py",
        "osworld-progress.py",
        "desktop/remote.py",
        "retry-limits.py",
        "add-glide.py",
        "desktop/coverage.py",
        "desktop/inputs.py",
        "macarena/run.py",
        "macarena/lex-adapter.py",
        "check-voice.py",
        "record-example.py",
        "render-comparisons.py",
    ):
        subprocess.run(
            [sys.executable, "-I", str(Path(__file__).resolve().parent / tool), "--help"],
            cwd=tmp,
            env={"PATH": tmp, "HOME": tmp},
            check=True,
            stdout=subprocess.DEVNULL,
            timeout=30,
        )
    for cli in (
        "osworld",
        "osworld_compare",
        "osworld_results",
        "macarena",
        "macarena_results",
        "interruption",
        "browser_live",
        "game_live",
        "cohort",
        "playback",
        "cekura",
        "playback_report",
        "recordings",
    ):
        subprocess.run(
            [sys.executable, "-I", "-m", "livestage." + cli, "--help"],
            cwd=tmp,
            env={"PATH": tmp, "HOME": tmp},
            check=True,
            stdout=subprocess.DEVNULL,
            timeout=30,
        )
    invalid = subprocess.run(
        [sys.executable, "-I", "-m", "livestage.cli", "games", tmp, "--check"],
        cwd=tmp,
        env={"PATH": tmp, "HOME": tmp},
        capture_output=True,
        timeout=20,
    )
    if invalid.returncode == 0 or b"Interrupted" not in invalid.stderr:
        raise RuntimeError("Game Bench accepted an incomplete directory")
    with patch.dict(os.environ, HOME=tmp, HOST_SECRET="must-not-leak", OPENAI_API_KEY="fake"):
        with patch("subprocess.check_output", return_value="VirtualMac2,1"), device_lock():
            try:
                with device_lock():
                    raise RuntimeError("shared audio device acquired twice")
            except RuntimeError as exc:
                if "device busy" not in str(exc):
                    raise
        probe = Path(tmp) / "probe"
        probe.write_text(
            f"#!{sys.executable} -I\n"
            + """
import json,sys,os
assert sys.argv[1:]==["-I","-m","livestage.worker"]
_,kind,settings=json.load(sys.stdin)
assert os.environ.get("LIVESTAGE_FOREGROUND")==settings.get("expected")
assert os.environ["PATH"]==os.defpath
assert "HOST_SECRET" not in os.environ
assert ("OPENAI_API_KEY" in os.environ)==(kind not in ("skydive","glide","games"))
print('{"ok":true}')
"""
        )
        probe.chmod(0o700)
        for kind in ("skydive", "glide", "games", "browser", "playback", "cekura"):
            if not invoke(probe, kind)["ok"]:
                raise RuntimeError("Bad worker environment")

        with patch.dict(os.environ, LIVESTAGE_FOREGROUND="1"):
            invoke(probe, "skydive", expected="1")
            invoke(probe, "glide", expected="1")
            invoke(probe, "browser")

    import livestage

    installed = Path(livestage.__file__).parent
    for name in (
        "interruptions.tsv",
        "Voice.swift",
        "Launcher.swift",
        "skydive_review.py",
        "games.json",
        "wob.tsv",
        "miniwob.tsv",
        "fdb.tsv",
        "macarena.tsv",
        "macarena_overrides.json",
    ):
        if not (installed / name).stat().st_size:
            raise RuntimeError(f"Empty asset {name}")

# Exercise the installed OSWorld reader and exporter with no CLI tools, credentials or network.
with tempfile.TemporaryDirectory() as tmp:
    from livestage.osworld import RELEASE

    base = Path(tmp)
    trials = []
    for i in range(1, 109):
        for product in ("skydive", "freefall"):
            uid = f"{i:03}"
            trial = dict(id=uid, product=product, sha256="a" * 64)
            trials.append(trial)
            trace = base / "runs" / product / uid / "trace"
            trace.mkdir(parents=True)
            result = dict(
                trial,
                release=RELEASE,
                score=0.5,
                seconds=3,
                actions=0,
                trace="trace",
                status="finish",
                model="1002633" if product == "skydive" else "gpt-6-luna",
            )
            if product == "freefall" and i <= 4:
                result["status"] = ("unconfirmed", "unknown_focus", "denied", "max_turns")[i - 1]
            (trace / "initial.jpg").write_bytes(b"private test frame")
            (trace / "steps.json").write_text("[]")
            (trace / "result.json").write_text(json.dumps(result))
            (trace.parent / "result.json").hardlink_to(trace / "result.json")
    (base / "plan.json").write_text(
        json.dumps(dict(tasks_verified=True, release=RELEASE, trials=trials))
    )

    def offline(*args):
        return subprocess.run(
            [sys.executable, "-I", *args],
            cwd=tmp,
            env={"PATH": tmp, "HOME": tmp},
            capture_output=True,
            text=True,
            timeout=30,
        )

    summary = offline(
        str(Path(__file__).with_name("osworld-progress.py").resolve()),
        tmp,
        "--require-complete",
        "--review",
    )
    summary.check_returncode()
    if len(json.loads(summary.stdout)["paired"]) != 108:
        raise RuntimeError("Paired coverage mismatch")
    output = offline("-m", "livestage.osworld_results", tmp)
    output.check_returncode()
    if len(json.loads(output.stdout)["rows"]) != 108 or "private" in output.stdout:
        raise RuntimeError("Unexpected OSWorld export")
    reasons = [r["freefall"]["status"] for r in json.loads(output.stdout)["rows"][:4]]
    if reasons != ["unconfirmed", "unknown_focus", "denied", "max_turns"]:
        raise RuntimeError("Terminal reasons changed during export")
    (base / "runs/freefall/052/result.json").unlink()
    if not offline("-m", "livestage.osworld_results", tmp).returncode:
        raise RuntimeError("Export accepted a missing counterpart")

# Exercise the installed MacArena planner, offline resumption and exporter without UTM or network.
with tempfile.TemporaryDirectory() as tmp:
    from livestage.macarena import EDITION, REVISION, inventory, overrides

    base = Path(tmp)
    items = inventory()
    profile = dict(
        model="deepseek-v4.1-flash-1214",
        reasoning_effort="high",
        max_turns=60,
        timeout_s=1800,
    )
    prod_meta = {
        "name": "openJiuwen",
        "revision": "41f28a14943074793dea3c267b9be704c22058ad",
        "repository": "https://github.com/openJiuwen-ai/computer-use",
    }
    plan_data = dict(
        release=EDITION,
        revision=REVISION,
        tasks_verified=True,
        products=["openjiuwen"],
        overrides=[],
        trials=[
            dict(
                id=item["id"],
                category=item["category"],
                path=item["path"],
                sha256=item["sha256"],
                prompt=item["prompt"],
            )
            for item in items
        ],
    )
    (base / "plan.json").write_text(json.dumps(plan_data))
    (base / "profile.json").write_text(json.dumps(profile))
    (base / "products.json").write_text(json.dumps({"openjiuwen": prod_meta}))
    for idx, item in enumerate(items):
        trace = base / "runs/openjiuwen" / item["id"] / "attempt-1"
        trace.mkdir(parents=True)
        tok = f"tok-{idx:04d}"
        (trace / "adapter_request.json").write_text(
            json.dumps(
                dict(
                    product="openjiuwen",
                    product_name=prod_meta["name"],
                    product_revision=prod_meta["revision"],
                    product_repository=prod_meta["repository"],
                    task_id=item["id"],
                    instruction=item["prompt"],
                    trial_token=tok,
                    model=profile["model"],
                    reasoning_effort=profile["reasoning_effort"],
                    max_turns=profile["max_turns"],
                    timeout_s=profile["timeout_s"],
                )
            )
        )
        import hashlib

        prov_payload = json.dumps(
            {
                "product": "openjiuwen",
                "task_id": item["id"],
                "trial_token": tok,
                "proxy_configured": True,
                "base_path": "/v1",
                "expected_model": profile["model"],
                "expected_reasoning_effort": profile["reasoning_effort"],
                "accepted_count": 1,
                "rejected_count": 0,
                "requests": [
                    {
                        "seq": 1,
                        "method": "POST",
                        "path": "/v1/chat/completions",
                        "accepted": True,
                        "model": profile["model"],
                        "reasoning_effort": profile["reasoning_effort"],
                        "body_sha256": "a" * 64,
                        "status_code": 200,
                        "response_valid": True,
                        "response_sha256": "b" * 64,
                    }
                ],
            }
        ).encode()
        (trace / "provider_requests.json").write_bytes(prov_payload)
        prov_sha = hashlib.sha256(prov_payload).hexdigest()

        (trace / "start.png").write_bytes(b"png")
        (trace / "final.png").write_bytes(b"png")
        shot_sha = hashlib.sha256(b"png").hexdigest()
        sc = 1 if idx else 0
        ov_entry = overrides().get(item["id"])
        grader_payload = json.dumps(
            {
                "product": "openjiuwen",
                "task_id": item["id"],
                "trial_token": tok,
                "task_sha256": item["sha256"],
                "override_type": ov_entry.get("override_type") if ov_entry else None,
                "has_evaluator_override": bool(ov_entry and "evaluator" in ov_entry),
                "graded": True,
                "forced_zero": False,
                "raw_upstream_score": sc,
                "raw_verified_score": sc,
                "score": sc,
                "upstream_score": sc,
            }
        ).encode()
        (trace / "grader_result.json").write_bytes(grader_payload)
        grader_sha = hashlib.sha256(grader_payload).hexdigest()

        agent_payload = json.dumps(
            {
                "product": "openjiuwen",
                "task_id": item["id"],
                "trial_token": tok,
                "provider_requests_sha256": prov_sha,
                "start_screenshot_sha256": shot_sha,
                "final_screenshot_sha256": shot_sha,
                "grader_result_sha256": grader_sha,
                "status": "completed",
                "turns": 12,
                "actions": 20,
                "elapsed_ms": 40000,
                "input_tokens": 10000,
                "cache_read_tokens": 5000,
                "output_tokens": 400,
            }
        ).encode()
        (trace / "agent_result.json").write_bytes(agent_payload)

        digest = hashlib.sha256(agent_payload).hexdigest()
        rec = dict(
            release=EDITION,
            product="openjiuwen",
            product_meta=prod_meta,
            profile=profile,
            id=item["id"],
            category=item["category"],
            task_sha256=item["sha256"],
            status="completed",
            trace_dir="attempt-1",
            trial=dict(
                score=1 if idx else 0,
                upstream_score=1 if idx else 0,
                status="completed",
                turns=12,
                actions=20,
                elapsed_ms=45000,
                input_tokens=10000,
                cache_read_tokens=5000,
                output_tokens=400,
                trace=digest,
            ),
        )
        encoded = json.dumps(rec).encode()
        (trace / "result.json").write_bytes(encoded)
        (trace.parent / "result.json").write_bytes(encoded)

    exported = subprocess.run(
        [sys.executable, "-I", "-m", "livestage.macarena_results", tmp],
        cwd=tmp,
        env={"PATH": tmp, "HOME": tmp},
        capture_output=True,
        text=True,
        timeout=30,
    )
    exported.check_returncode()
    parsed = json.loads(exported.stdout)
    if len(parsed["rows"]) != 49 or parsed["rows"][0]["runs"]["openjiuwen"]["score"] != 0:
        raise RuntimeError("MacArena export dropped a completed failure")
    (base / "runs/openjiuwen" / items[-1]["id"] / "result.json").unlink()
    missing = subprocess.run(
        [sys.executable, "-I", "-m", "livestage.macarena_results", tmp],
        cwd=tmp,
        env={"PATH": tmp, "HOME": tmp},
        capture_output=True,
        text=True,
        timeout=30,
    )
    if not missing.returncode:
        raise RuntimeError("MacArena export accepted a partial cohort")
