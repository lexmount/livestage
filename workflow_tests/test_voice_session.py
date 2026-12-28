import unittest
from unittest.mock import patch


class VoiceSession(unittest.IsolatedAsyncioTestCase):
    async def test_realtime_stop_trial_requests_audio_from_provider(self):
        try:
            import freefall.live
        except ModuleNotFoundError:
            self.skipTest("Requires the Freefall voice worker")
        from livestage.freefall_profile import REALTIME, listen

        class SessionReady(Exception):
            pass

        sessions = []

        async def observe(agent):
            sessions.append(agent.backend.session_update("test", [])["session"])
            raise SessionReady

        with (
            patch.dict("os.environ", OPENAI_API_KEY="test"),
            patch("livestage.action_live.read_speech", return_value=memoryview(b"")),
            patch.object(freefall.live.LiveAgent, "start", observe),
            self.assertRaises(SessionReady),
        ):
            await listen(None, None, REALTIME)
        self.assertEqual(sessions[0]["output_modalities"], ["audio"])
