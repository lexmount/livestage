import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from livestage.worker import code_id

ROOT = Path(__file__).resolve().parents[1]
runner = runpy.run_path(str(ROOT / "scripts/freefall-round.py"))


class CohortTests(unittest.TestCase):
    def test_unexpected_guest_size_blocks_action_mapping(self):
        import base64
        import io

        from PIL import Image

        from livestage.osworld_direct import image_bytes

        for size in [(1920, 1080), (1100, 800)]:
            buf = io.BytesIO()
            Image.new("RGB", size).save(buf, format="JPEG")
            raw = base64.b64encode(buf.getvalue())
            if size[0] == 1920:
                self.assertEqual(Image.open(io.BytesIO(image_bytes(raw))).size, (1280, 720))
            else:
                with self.assertRaises(ValueError):
                    image_bytes(raw)

    def test_transient_quota_recovery_and_permanent_failure(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.dict(runner["run"].__globals__, backoff=Mock()) as scope,
        ):
            wait = scope["backoff"]
            out = Path(folder)
            # A provider interruption before the second result. The first stays intact.
            marker = out / "attempt"
            cmd = [
                sys.executable,
                "-c",
                f"""
from pathlib import Path
marker = Path({str(marker)!r})
if not marker.exists():
    marker.touch()
    raise SystemExit('Exceeded your current quota')
""",
            ]
            self.assertTrue(runner["run"](out, "audio", cmd, retry=True))
            self.assertIn(90, [call.args[0] for call in wait.call_args_list])
            wait.reset_mock()
            self.assertFalse(
                runner["run"](
                    out, "web", [sys.executable, "-c", "raise SystemExit('bad input')"], retry=True
                )
            )
            self.assertEqual(wait.call_count, 1)

    def test_guest_shortcuts_confined_to_direct_input(self):
        from livestage.freefall_mac import command

        valid = runpy.run_path(str(ROOT / "scripts/desktop/remote.py"))["valid"]
        for keys in (["cmd", "f"], ["shift", "tab"], ["left"], ["cmd", "s"]):
            wire = command(SimpleNamespace(verb="press", args={"keys": keys}))
            self.assertTrue(valid(wire, direct=True))
            self.assertFalse(valid(wire))
        self.assertFalse(valid("tab\nreturn", direct=True))
        self.assertFalse(valid("cmd+q", direct=True))
        self.assertTrue(valid("wheel 511 310 2 -6", direct=True))
        self.assertFalse(valid("wheel 1024 310 2 -6", direct=True))
        self.assertFalse(valid("wheel 511 310 2 -6"))

    def test_ubuntu_recording_exception(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(subprocess, "run"),
            patch.dict(runner["ubuntu"].__globals__, run=Mock(return_value=True)) as scope,
        ):
            args = SimpleNamespace(
                out=Path(folder),
                worker="worker",
                host="test",
                plan="plan",
                judge="judge",
                checkout="checkout",
                ffmpeg="ffmpeg",
            )
            self.assertTrue(runner["ubuntu"](args))
            jobs = [c.args[2] for c in scope["run"].call_args_list]
            self.assertEqual(len(jobs), 108)
            self.assertEqual(
                [j[j.index("freefall") - 1] for j in jobs if "--live" not in j], ["050"]
            )

    def test_confirmations_stay_in_scope(self):
        from livestage.freefall_mac import consent

        def press(*keys):
            return SimpleNamespace(verb="press", args={"keys": list(keys)})

        field = dict(role="AXWindow", app="com.apple.finder")
        confirmation = SimpleNamespace(action="confirm", force=False)
        self.assertTrue(consent(press("cmd", "f"), confirmation, field))
        self.assertFalse(consent(press("return"), confirmation, field))
        self.assertFalse(
            consent(press("cmd", "f"), confirmation, dict(field, role="AXSecureTextField"))
        )
        capture = press("shift", "cmd", "5")
        self.assertFalse(consent(capture, confirmation, field))
        self.assertTrue(consent(capture, confirmation, field, True))
        confirmation.force = True
        self.assertFalse(consent(capture, confirmation, field, True))
        self.assertFalse(consent(press("cmd", "space"), confirmation, None))

    def test_spotlight_confirmation_is_limited_to_known_apps(self):
        from livestage.freefall_mac import consent

        field = dict(role="AXTextField", app="com.apple.Spotlight")
        v = SimpleNamespace(action="confirm", force=False)
        launch = SimpleNamespace(verb="press", args={"keys": ["return"]})
        text = SimpleNamespace(verb="type", args={"text": "QuickTime Player"})
        self.assertTrue(consent(text, v, field))
        self.assertTrue(consent(launch, v, field, query="quicktime player"))
        self.assertFalse(consent(launch, v, field))
        self.assertFalse(
            consent(launch, v, dict(field, app="com.apple.Safari"), query="quicktime player")
        )
        self.assertFalse(
            consent(launch, v, dict(field, role="AXSecureTextField"), query="quicktime player")
        )
        text.args["text"] = "Terminal"
        self.assertFalse(consent(text, v, field))
        self.assertFalse(consent(launch, v, field, query="terminal"))

    def test_finder_selection_preserves_modifiers_without_leaking_to_typing(self):
        from livestage.freefall_mac import command

        valid = runpy.run_path(str(ROOT / "scripts/desktop/remote.py"))["valid"]
        click = SimpleNamespace(verb="click", args=dict(button="left", count=1, x=402, y=265))
        for key in ("cmd", "shift"):
            wire = command(click, [key])
            self.assertEqual(wire, key + "click 402 265")
            self.assertTrue(valid(wire, direct=True))
            self.assertFalse(valid(wire))
            self.assertFalse(valid(wire + "\nreturn", direct=True))
        self.assertIsNone(command(click, ["option"]))
        self.assertIsNone(command(SimpleNamespace(verb="type", args={"text": "q"}), ["cmd"]))
        self.assertFalse(valid("cmdclick 1024 0", direct=True))
        self.assertEqual(command(click, []), "click 402 265")

    def test_targeted_recovery_never_expands_a_selection(self):
        select = runner["selected"]
        rows = [{"task_id": str(i)} for i in range(4)]
        self.assertEqual(select(rows, ["2", "0"]), [rows[0], rows[2]])
        for invalid in (["0", "2", "2"], ["1", "missing"]):
            with self.assertRaises(ValueError):
                select(rows, invalid)

    def test_providers_are_separate_cohorts(self):
        from livestage.freefall_profile import GEMINI_FALLBACK, LIVE, REALTIME, REV
        from livestage.interruption import versions
        from livestage.playback import check_profile

        for route in (GEMINI_FALLBACK, REALTIME):
            recorded = {"backend": route, "revision": REV}
            check_profile(recorded, route)
            with self.assertRaises(ValueError):
                check_profile(recorded, LIVE)
            for suite in ("cekura", "fdb"):
                self.assertNotEqual(
                    versions("freefall", suite, route=route)[0],
                    versions("freefall", suite, route=LIVE)[0],
                )

    def test_broken_audio_capture_only_retries_missing_input(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.dict(runner["run"].__globals__, backoff=Mock()),
        ):
            root = Path(folder)
            cached = root / "audio/user_interruption/cache/1.json"
            cached.parent.mkdir(parents=True)
            cached.write_bytes(b"original")
            script = f"""
from pathlib import Path
folder = Path({str(cached.parent)!r})
assert (folder / '1.json').read_bytes() == b'original'
if not (folder / 'broken').exists():
    (folder / 'broken').touch()
    raise SystemExit('ValueError: Invalid loopback frames')
(folder / '2.json').write_bytes(b'valid')
"""
            self.assertTrue(
                runner["run"](root, "user_interruption", [sys.executable, "-c", script], retry=True)
            )
            self.assertEqual((cached.parent / "2.json").read_bytes(), b"valid")


class ActionResumeTests(unittest.TestCase):
    def test_isolated_interruption_does_not_repeat_scored_clips(self):
        calls = []

        def run(out, name, cmd, **kwargs):
            calls.append(cmd[-1])
            return calls != ["a"]

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("subprocess.check_output", return_value=code_id()),
            patch.object(sys, "argv", ["round", "actions", tmp, tmp, "--worker", sys.executable]),
            patch("pathlib.Path.home", return_value=Path(tmp)),
            patch("livestage.interruption.inventory", return_value=["a", "b"]),
            patch("livestage.interruption.events", return_value=["c"]),
            patch.dict(runner["main"].__globals__, run=run),
        ):
            self.assertTrue(runner["main"]())
        self.assertEqual(calls, ["a", "b", "c", "a"])


class RecoveryTests(unittest.TestCase):
    def test_lost_connection_then_success_preserves_other_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            saved = root / "ubuntu/freefall/001/result.json"
            saved.parent.mkdir(parents=True)
            saved.write_text('{"score":0}')
            calls = []

            def attempt(cmd, **kwargs):
                key = cmd[cmd.index("freefall") - 1]
                calls.append(key)
                if key == "002" and calls.count(key) == 1:
                    kwargs["stdout"].write(b"TimeoutError\n")
                    return 1
                result = root / "ubuntu/freefall" / key / "result.json"
                result.parent.mkdir(parents=True, exist_ok=True)
                if key != "001":
                    result.write_text('{"score":0.5}')
                return 0

            with (
                patch.object(subprocess, "run"),
                patch.dict(runner["run"].__globals__, child=attempt, backoff=Mock()),
            ):
                args = SimpleNamespace(
                    out=root,
                    worker="worker",
                    host="host",
                    plan="plan",
                    judge="judge",
                    checkout="source",
                    ffmpeg="ffmpeg",
                    case=["001", "002", "050"],
                )
                self.assertTrue(runner["ubuntu"](args))
            self.assertEqual(calls, ["001", "002", "002", "050"])
            self.assertEqual(saved.read_text(), '{"score":0}')

    def test_clean_exit_without_trial_is_not_success(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(subprocess, "run"),
            patch.dict(runner["run"].__globals__, child=Mock(return_value=0)),
        ):
            args = SimpleNamespace(
                out=Path(tmp),
                worker="worker",
                host="host",
                plan="plan",
                judge="judge",
                checkout="source",
                ffmpeg="ffmpeg",
                case=["021"],
            )
            self.assertFalse(runner["ubuntu"](args))

    def test_hung_child_releases_the_lock_and_reports_failure(self):
        import fcntl
        import json

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            lock = out / "task.lock"
            command = [
                sys.executable,
                "-c",
                "import fcntl,time,sys; f=open(sys.argv[1],'w'); fcntl.flock(f,fcntl.LOCK_EX); time.sleep(60)",
                str(lock),
            ]
            with self.assertRaises(subprocess.TimeoutExpired):
                with runner["progress"](out, "ubuntu", interval=0.05) as publish:
                    publish(task="ubuntu-017", phase="running")
                    runner["child"](command, timeout=0.5, stderr=subprocess.DEVNULL)
            with lock.open() as stream:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            status = json.loads(next(out.glob("ubuntu-*.json")).read_text())
            self.assertEqual(status["phase"], "interrupted")
            self.assertNotEqual(status["exit_code"], 0)

    def test_progress_ignores_previous_attempt_and_does_not_disclose_actions(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "logs").mkdir()
            path = out / "logs/ubuntu-001.log"
            path.write_text("001 grading\n")
            state = dict(
                lane="ubuntu", task="ubuntu-001", phase="running", start_byte=path.stat().st_size
            )
            self.assertEqual(runner["activity"](out, state)["stage"], "guest setup")
            for line, stage in [
                ("001 ready", "acting"),
                ("001 3 private", "acting"),
                ("001 grading", "grading"),
            ]:
                with path.open("a") as stream:
                    stream.write(line + "\n")
                result = runner["activity"](out, state)
                self.assertEqual(result["stage"], stage)
                self.assertNotIn("private", str(result))

    def test_dead_guest_does_not_queue_an_entire_cohort(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(subprocess, "run"),
            patch.dict(runner["run"].__globals__, child=Mock(return_value=1)) as scope,
        ):
            args = SimpleNamespace(
                out=Path(tmp),
                worker="worker",
                host="host",
                plan="plan",
                judge="judge",
                checkout="source",
                ffmpeg="ffmpeg",
                case=None,
            )
            self.assertFalse(runner["ubuntu"](args))
            self.assertLessEqual(scope["child"].call_count, 3)

    def test_heartbeat_cannot_keep_an_idle_job_alive(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            with self.assertRaises(subprocess.TimeoutExpired):
                runner["child"](
                    [sys.executable, "-c", "import time; time.sleep(10)"],
                    timeout=5,
                    idle_timeout=0.25,
                    activity_path=out / "silent",
                    stderr=subprocess.DEVNULL,
                )


class BillingFailure(unittest.TestCase):
    def test_no_second_call_or_next_task_after_credit_exhaustion(self):
        for msg in (
            "ConnectionClosedError: received 1013 insufficient_quota.credit_balance_exhausted",
            "Freefall planner request failed: You have no credits remaining",
        ):
            with tempfile.TemporaryDirectory() as folder, patch.dict(
                runner["run"].__globals__, backoff=Mock()
            ) as scope:
                with self.assertRaisesRegex(RuntimeError, "credits"):
                    runner["run"](Path(folder), "audio",
                                  [sys.executable, "-c", f"raise SystemExit({msg!r})"], retry=True)
                self.assertEqual(scope["backoff"].call_count, 1)
