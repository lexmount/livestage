import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from livestage.action_live import tool_summary
from livestage.osworld_live import osworld_planner


class Diagnostics(unittest.IsolatedAsyncioTestCase):
    def test_preserve_unaffected_guest_trials_without_mixing_recovery_policies(self):
        from livestage.osworld_live import PLANNER_POLICY, compatible_planner

        self.assertFalse(compatible_planner({"status": "done"}))
        self.assertTrue(compatible_planner({"status": "done", "blank_turns": []}))
        for record in [
            {"status": "done", "blank_turns": [{"retry": True}]},
            {"status": "message_limit", "blank_turns": []},
            {"status": "empty_response", "blank_turns": []},
        ]:
            self.assertFalse(compatible_planner(record))
            self.assertTrue(compatible_planner(dict(record, planner_policy=PLANNER_POLICY)))

    def test_busy_desktop_invalidates_session(self):
        for error in ("AgentActing: busy", "LockUnavailable: can't lock"):
            with self.assertRaises(RuntimeError):
                tool_summary([dict(tool="act", result={"ok": False, "error": error})], 0)

    def test_batch_boundaries_without_private_content(self):
        events = [
            {"user": "private"},
            dict(
                tool="act",
                t=7.5,
                ms=3300,
                args={"lines": ["click @private", "wait 500"]},
                result={"ok": True, "done": ["private", "private"]},
            ),
        ]
        self.assertEqual(
            tool_summary(events, 10),
            [dict(name="act", ok=True, start_ms=-2500, elapsed_ms=3300, lines=2, completed=2)],
        )

    async def test_only_completed_blank_turns_can_be_recovered(self):
        class Provider:
            async def stream(self, replies):
                chunks, used = replies.pop(0)
                self.timing = SimpleNamespace(output_tokens=used)
                for chunk in chunks:
                    if isinstance(chunk, Exception):
                        raise chunk
                    yield chunk

        http = SimpleNamespace(
            TimeoutException=TimeoutError,
            NetworkError=ConnectionError,
            RemoteProtocolError=EOFError,
        )
        with patch.dict(sys.modules, httpx=http):
            for initial, expected, left in [
                (([], 35), ["click"], 0),
                (([" ", "\n"], 14), ["click"], 0),
                (([], None), [], 1),
                ((["click"], 45), ["click"], 1),
            ]:
                queue = [initial, (["click"], 8)]
                p = osworld_planner(Provider)()
                self.assertEqual([v async for v in p.stream(queue)], expected)
                self.assertEqual(len(queue), left)
            for failure in (ValueError("refusal"), TimeoutError()):
                queue = [(["press", failure], 5), (["press"], 7)]
                with self.assertRaises(type(failure)):
                    async for _ in p.stream(queue):
                        pass
                self.assertEqual(len(queue), 1)
            queue = [([], 34), ([], 25), (["press"], 7)]
            self.assertEqual([v async for v in p.stream(queue)], [])
            self.assertEqual(len(queue), 1)

    async def test_recovery_records_usage_and_preserves_command_boundaries(self):
        import runpy
        from pathlib import Path

        counts = runpy.run_path(str(Path(__file__).parents[1] / "scripts/osworld-client.py"))[
            "DecisionCounts"
        ]()

        class Provider:
            attempts = 0

            async def stream(self):
                self.attempts += 1
                self.timing = SimpleNamespace(output_tokens=60)
                if self.attempts == 2:
                    for part in ["\n", "click ", "32 10\n"]:
                        yield part

        with patch.dict(sys.modules, httpx=SimpleNamespace()):
            for recover in [True, False]:
                planner = osworld_planner(Provider, counts, recover_empty=recover)()
                result = "".join([chunk async for chunk in planner.stream()])
                self.assertEqual(result, "\nclick 32 10\n" if recover else "")
                self.assertEqual(counts.blanks[-1], {"output_tokens": 60, "retry": recover})

    async def test_repeated_empty_turn_prompts_are_distinct_and_never_duplicate_input(self):
        from dataclasses import dataclass

        @dataclass(frozen=True)
        class Message:
            role: str
            content: str

        calls = []

        class Provider:
            async def stream(self, messages, *, images):
                calls.append((messages[-1].content, images))
                self.timing = SimpleNamespace(output_tokens=91)
                if len(calls) == 3:
                    yield "click 300 500"

        messages = [Message("system", "Use the GUI"), Message("user", "Locate the file")]
        with patch.dict(sys.modules, httpx=SimpleNamespace()):
            p = osworld_planner(Provider)()
            result = [c async for c in p.stream(messages, images=("frame",))]
        self.assertEqual(result, ["click 300 500"])
        self.assertEqual(len({c[0] for c in calls}), 3)
        self.assertEqual(messages[-1].content, "Locate the file")
        self.assertTrue(
            all(t.startswith(messages[-1].content) and i == ("frame",) for t, i in calls)
        )
