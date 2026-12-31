import asyncio
import base64
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from livestage.osworld_live import DesktopFeed, verify_recordings


class Checkpoints(unittest.IsolatedAsyncioTestCase):
    async def test_feed_without_encoder(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("asyncio.create_subprocess_exec", side_effect=AssertionError),
        ):
            root = Path(tmp)
            feed = DesktopFeed()
            clips = []

            async def stream():
                for n in range(6):
                    await asyncio.sleep(0.015)
                    feed.latest = base64.b64encode(bytes([n])).decode()
                    feed.updated.set()

            producer = asyncio.create_task(stream())
            async with feed.capture(None, root / "desktop-0.mp4", None, clips):
                await producer
                await asyncio.sleep(0.02)
            result = dict(seconds=clips[0]["seconds"], recordings=clips)
            verify_recordings(root, result)
            self.assertFalse(list(root.glob("*.mp4")))
            frame = root / "desktop-0.jpg"
            self.assertEqual(frame.read_bytes(), bytes([5]))
            frame.write_bytes(b"changed")
            with self.assertRaises(ValueError):
                verify_recordings(root, result)
            clips.clear()
            producer = asyncio.create_task(stream())
            with self.assertRaises(ExceptionGroup) as error:
                async with feed.capture(None, root / "desktop-1.mp4", None, clips):
                    await producer
                    raise RuntimeError("planner")
            self.assertEqual(str(error.exception.exceptions[0]), "planner")
            self.assertTrue((root / "desktop-1-error.jpg").is_file())
            self.assertFalse(clips)


class ResultSettings(unittest.TestCase):
    def test_live_voice_is_not_the_web_transcriber(self):
        from livestage.run_settings import settings_for

        def values(key):
            return [row["en"][2] for row in settings_for(key)["freefall"]["rows"]]

        self.assertIn("GPT-4o mini Transcribe", values("standalone"))
        for study in ("actions", "fdb-action", "fdb-acoustic"):
            self.assertIn("Gemini 4 Live", values(study))
            self.assertNotIn("GPT-4o mini Transcribe", values(study))
        for key, budget in (
            ("standalone", "600"),
            ("mac-desktop", "4096"),
            ("osworld-v21", "16384"),
        ):
            self.assertIn(budget, values(key))
