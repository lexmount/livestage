import importlib.util
import unittest


@unittest.skipUnless(importlib.util.find_spec("freefall"), "requires a pinned worker")
class Unattended(unittest.IsolatedAsyncioTestCase):
    async def test_product_confirmation_modes(self):
        from freefall.commands import parse_line
        from freefall.safety.gate import SafetyGate, Verdict

        from livestage.freefall_profile import settings

        cfg = settings(desktop=True)
        calls = []

        async def fixture(cmd, verdict):
            calls.append(cmd.verb)
            return cmd.verb == "click"

        gate = SafetyGate(None, live=True, confirmations=cfg.confirmations, confirm=fixture)
        click = parse_line("click 12 15", width=900, height=600)
        ordinary = await gate.finalize(click, Verdict("confirm"))
        self.assertEqual(ordinary.action, "allow")
        self.assertEqual(calls, [])
        forced = await gate.finalize(click, Verdict("confirm", force=True))
        self.assertEqual(forced.action, "allow")
        blocked = await gate.finalize(click, Verdict("deny"))
        self.assertEqual(blocked.action, "deny")
        self.assertEqual(calls, ["click"])


class SkydiveReview(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, states, *, extra_tab=False):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from livestage.skydive_review import Review

        page = SimpleNamespace(url="about:blank", evaluate=AsyncMock())
        page.context = SimpleNamespace(pages=[page, object()] if extra_tab else [page])
        monitor = Review()
        called = []

        def launch(command):
            called.append(command)
            return next(states)

        await monitor.start(page, launch)
        try:
            await asyncio.sleep(0.15)
        finally:
            await monitor.finish()
        self.assertEqual(called, ["review-" + page.evaluate.call_args.args[1]])

    async def test_prompt_must_clear_before_second_press(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from livestage.skydive_review import Review

        page = SimpleNamespace(url="about:blank", evaluate=AsyncMock())
        page.context = SimpleNamespace(pages=[page])
        monitor = Review()
        calls = []
        states = iter(["approved", "pending", "none", "approved"])
        loop = asyncio.get_running_loop()
        done = asyncio.Event()

        def launch(name):
            calls.append(name.split("-")[0])
            state = next(states)
            if len(calls) == 4:
                loop.call_soon_threadsafe(done.set)
            return state

        await monitor.start(page, launch)
        try:
            await asyncio.wait_for(done.wait(), 6)
        finally:
            await monitor.finish()
        self.assertEqual(calls, ["review", "verify", "verify", "review"])

    async def test_single_response_and_shutdown(self):
        for state in ("none", "approved"):
            await self.exercise(iter([state]))

    async def test_no_score_on_ambiguous_or_unavailable_control(self):
        for state in ("unresolved", "unknown"):
            with self.assertRaisesRegex(RuntimeError, "review stopped"):
                await self.exercise(iter([state]))
        with self.assertRaisesRegex(RuntimeError, "left its test tab"):
            await self.exercise(iter([]), extra_tab=True)


if __name__ == "__main__":
    unittest.main()
