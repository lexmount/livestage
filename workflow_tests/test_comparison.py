import unittest
from types import SimpleNamespace

from livestage.comparison import compare


class ReleaseTests(unittest.TestCase):
    def test_keep_unfinished_and_zero_grades_and_the_other_agent(self):
        reference = SimpleNamespace(
            digest="approved",
            kind="browser",
            rows=[dict(id=str(i), arm="typed") for i in range(3)],
            snapshot=lambda: dict(samples=[dict(skydive=True) for _ in range(3)], performance={}),
        )
        records = {
            f"typed/{i}": dict(trace=f"{i:064x}", raw=v, done=v is not None, elapsed_ms=i)
            for i, v in enumerate((1, 0, None))
        }
        section = dict(baseline="approved", records=records)
        result = compare(reference, section)
        self.assertEqual([r["freefall"] for r in result["samples"]], [True, False, False])
        self.assertTrue(all(r["skydive"] for r in result["samples"]))
        self.assertEqual(result["performance"]["freefall"]["times"]["typed"]["n"], 3)
        with self.assertRaises(ValueError):
            compare(reference, dict(section, baseline="changed"))
        with self.assertRaises(ValueError):
            compare(reference, dict(section, records={**records, "typed/1": records["typed/0"]}))
        records["typed/3"] = records.pop("typed/2")
        with self.assertRaises(ValueError):
            compare(reference, section)


class ExportTests(unittest.TestCase):
    def setUp(self):
        import runpy
        import tempfile
        from pathlib import Path

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.api = runpy.run_path(
            str(Path(__file__).resolve().parents[1] / "scripts/export-freefall.py")
        )

    def test_recorded_ubuntu_and_snapshot_round_trip(self):
        import json
        from unittest.mock import patch

        from livestage import osworld, osworld_results
        from livestage.freefall_profile import REV
        from livestage.osworld_live import PLANNER_POLICY

        keys = ["050", "084"]
        plan = self.root / "plan.json"
        plan.write_text("{}")
        reference = SimpleNamespace(
            digest="approved",
            kind="ubuntu",
            rows=[dict(id=k) for k in keys],
            snapshot=lambda: dict(samples=[dict(skydive=0.4) for _ in keys], performance={}),
        )
        for key in keys:
            path = self.root / "ubuntu" / "freefall" / key
            (path / "trace").mkdir(parents=True)
            row = dict(
                product="freefall",
                model="gpt-6-luna",
                keyboard="guest-v1",
                interface="direct-v4",
                decision_policy="brain-deadline",
                planner_policy=PLANNER_POLICY,
                execution_host="local",
                task_seconds=3600,
                task_turns=500,
                max_tokens=16384,
                guest_confirmations=0,
                blank_turns=[],
                status="step_limit",
                platform="linux",
                freefall_revision=REV,
                decider="openai:gpt-6-luna",
                observations=[{"kept": 5}],
                trace="trace",
                actions=1,
                seconds=10,
                score=0.06,
                display_mode="action_snapshots",
            )
            if key != "050":
                row.update(recordings=[{"file": "desktop.mp4"}], display_mode="live")
            (path / "result.json").write_text(json.dumps(row))
            (path / "trace/steps.json").write_text(json.dumps([[1, "click 10 20", "frame"]]))
        with (
            patch.object(osworld_results, "IDS", keys),
            patch.object(osworld, "pending", return_value=[]),
        ):
            records = dict(self.api["ubuntu"](self.root, plan))
            snapshot = self.root / "ubuntu/freefall/050/result.json"
            saved = json.loads(snapshot.read_bytes())
            for invalid in (dict(task_seconds=600), dict(task_turns=200), dict(interface="unknown"), dict(recordings=[{"file": "desktop.mp4"}])):
                snapshot.write_text(json.dumps({**saved, **invalid}))
                with self.assertRaises(ValueError):
                    dict(self.api["ubuntu"](self.root, plan))
        self.assertNotIn("input_mode", records["050"]["trial"])
        trial = records["084"]["trial"]
        self.assertEqual(trial["input_mode"], "direct-v4")
        section = dict(baseline="approved", records=records)
        result = compare(reference, section, revision=REV)
        self.assertEqual(result["samples"][1], dict(skydive=0.4, freefall=0.06))
        for mode in ("live-guest-v1", "direct-v1"):
            trial["input_mode"] = mode
            compare(reference, section)
            with self.assertRaises(ValueError):
                compare(reference, section, revision=REV)
        trial["input_mode"] = "unknown"
        with self.assertRaises(ValueError):
            compare(reference, section)

    def test_intact_old_browser_cache_requires_exact_review(self):
        import json

        from harness.record_io import canonical_json_sha256 as sha

        path = self.root / "case.json"
        row = dict(revision="old", binding=sha(["old", {}, "a", "input"]), result=dict(done=True))
        row["digest"] = sha(row, allow_nan=False)
        path.write_text(json.dumps(row))
        cached = self.api["cached"]
        with self.assertRaisesRegex(ValueError, "Stale"):
            cached(path, {}, "a", "input", "new")
        self.assertEqual(cached(path, {}, "a", "input", "new", row["digest"])[0], row["result"])

    def test_mac_recovery_requires_reviewed_digest_or_current_executor(self):
        import hashlib
        import json
        import runpy
        from pathlib import Path

        folder = self.root / "mac/lookup/freefall"
        folder.mkdir(parents=True)
        profile = runpy.run_path(str(Path(self.api["__file__"]).parent / "desktop/remote.py"))[
            "build_profile"
        ]("lookup", "freefall", official=True)
        profile["code"]["remote.py"] = "old"
        row = dict(
            id="a",
            task="task",
            profile=profile,
            actions=[],
            metrics=dict(capture=dict(kept=1), confirmations=[], unsupported=[]),
            status="done",
            score=0,
        )
        row["digest"] = hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()
        (folder / "a.json").write_text(json.dumps(row))
        s = SimpleNamespace(
            kind="desktop", rows=[dict(id="a", done=True, edition="lookup-1", digest="task")]
        )
        with self.assertRaisesRegex(ValueError, "Stale"):
            list(self.api["mac"]([self.root], s, {}))
        self.assertEqual(next(self.api["mac"]([self.root], s, {"a": row["digest"]}))[1]["grade"], 0)

    def test_completed_levels_do_not_override_failed_input_or_missing_end(self):
        import json

        from livestage.game_session import check_log, session_digest

        folder = self.root / "game"
        folder.mkdir()
        (folder / "record.json").write_text(
            json.dumps([dict(levels=[dict(state="timeout"), dict(state="giveup")] * 25)])
        )
        for file in ["profile.json", "index.html", "runner.py"]:
            (folder / file).write_text("{}")
        pages = [dict(kind="page", frames=29), dict(kind="event")]
        end = dict(kind="end", saved=1)

        def log(items):
            (folder / "log.jsonl").write_text("\n".join(map(json.dumps, items)))

        for items in [
            pages,
            pages + [dict(kind="event_error"), end],
            [pages[0], end],
            [pages[1], end],
        ]:
            log(items)
            with self.assertRaises(RuntimeError):
                list(self.api["game"](self.root))
        log(pages + [end])
        check_log(folder)
        with self.assertRaisesRegex(ValueError, "Unverified"):
            list(self.api["game"](self.root))
        (folder / "completed.sha256").write_text(session_digest(folder))
        log(pages + pages + [end])
        with self.assertRaisesRegex(ValueError, "Unverified"):
            list(self.api["game"](self.root))


class MethodIsolationTests(unittest.TestCase):
    def test_fingerprint_depends_on_task_and_prompt_not_score(self):
        from livestage.comparison import input_digest

        row = dict(id="A", arm="typed", prompt="Click OK", free=False)
        study = SimpleNamespace(kind="browser", rows=[row])
        before = input_digest(study)
        row["free"] = True
        self.assertEqual(input_digest(study), before)
        row["prompt"] = "Click Cancel"
        self.assertNotEqual(input_digest(study), before)

    def test_reject_wrong_voice_profile_even_with_valid_release(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from livestage.comparison import LEGACY_REV, load
        from livestage.freefall_profile import GEMINI_FALLBACK, LUNA, REALTIME, REV

        with TemporaryDirectory() as root:
            p = Path(root) / "cohort.json"
            for revision, live in [
                (LEGACY_REV, REALTIME),
                (REV, GEMINI_FALLBACK),
                (REV, dict(actions=REALTIME, audio=GEMINI_FALLBACK)),
            ]:
                p.write_text(json.dumps(dict(revision=revision, live=live, planner=LUNA)))
                with self.assertRaisesRegex(ValueError, "Unknown release"):
                    list(load([], p))

            for revision, live in [(LEGACY_REV, GEMINI_FALLBACK), (REV, REALTIME)]:
                p.write_text(json.dumps(dict(revision=revision, live=live, planner=LUNA, studies={})))
                with self.assertRaisesRegex(ValueError, "Incomplete comparison"):
                    list(load([], p))


class GameRecovery(unittest.TestCase):
    def test_error_after_play_is_not_a_provider_outage(self):
        from livestage.game_session import failure_streak

        self.assertEqual(failure_streak(24, SimpleNamespace(status="error", commands=35)), 0)
        self.assertEqual(failure_streak(24, SimpleNamespace(status="error", commands=0)), 25)
        self.assertEqual(failure_streak(24, None), 25)

    def test_provider_spending_limit_ends_session_even_after_play(self):
        from livestage.game_session import failure_streak

        for commands in (0, 20):
            result = SimpleNamespace(
                status="error",
                commands=commands,
                error="HTTP 402 from localhost: Budget exceeded: provider budget exceeded",
            )
            with self.assertRaisesRegex(RuntimeError, "No credits remaining"):
                failure_streak(0, result)
        for error in ("Task time budget exceeded", "HTTP 503 from localhost"):
            result = SimpleNamespace(status="error", commands=0, error=error)
            self.assertEqual(failure_streak(0, result), 1)
