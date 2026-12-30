import unittest
from types import SimpleNamespace as Obj

from livestage.freefall_mac import consent


class DirectGuest(unittest.TestCase):
    def test_finder_navigation_and_clipboard(self):
        from livestage.freefall_mac import command

        for key, expected in [
            ("[", "finder-back"),
            ("]", "finder-forward"),
            ("v", "paste"),
            ("c", "copy"),
        ]:
            self.assertEqual(command(Obj(verb="press", args={"keys": ["cmd", key]})), expected)
        self.assertIsNone(command(Obj(verb="press", args={"keys": ["cmd", "option", "["]})))

    def test_desktop_coordinates_and_keyboard_have_no_browser_offset(self):
        from livestage.osworld_direct import wire

        result = Obj(command=Obj(verb="click", args={}), events=[Obj(x=640, y=360)])
        self.assertEqual(wire(result, [], []), "click 960 540")
        result.command.verb = "drag"
        result.events = [Obj(x=0, y=0), Obj(x=1279, y=719)]
        self.assertEqual(wire(result, [], ["shift"]), "with shift drag 0 0 1919 1079")
        result.command.verb = "press"
        result.events = [Obj(kind="key_down", key="cmd"), Obj(kind="key_down", key="s")]
        self.assertEqual(wire(result, ["ctrl+s"], []), "ctrl+s")
        self.assertIsNone(wire(result, [], []))
        result.command.verb = "move"
        result.events = [Obj(x=-1, y=12)]
        with self.assertRaises(ValueError):
            wire(result, [], [])

    def test_disposable_editor_supports_unicode_but_sensitive_targets_stay_closed(self):
        v = Obj(force=False, action="confirm")
        text = Obj(verb="type", args={"text": "Quarterly report 季度总结 " * 5})
        for app in ["com.apple.iWork.Pages", "com.apple.iWork.Keynote", "com.apple.Notes"]:
            field = dict(app=app, role="AXTextArea")
            self.assertTrue(consent(text, v, field))
            self.assertFalse(consent(text, v, dict(field, role="AXSecureTextField")))
            self.assertTrue(consent(text, Obj(force=True, action="confirm"), field))
            self.assertFalse(consent(text, Obj(force=True, action="deny"), field))
            self.assertFalse(
                consent(
                    text, Obj(force=True, action="confirm"), dict(field, role="AXSecureTextField")
                )
            )
        for app in ["com.apple.Terminal", "com.apple.Safari", "com.apple.mail"]:
            self.assertFalse(consent(text, v, dict(app=app, role="AXTextArea")))
        self.assertFalse(consent(text, v, None))

    def test_finder_without_a_focused_field_only_allows_navigation(self):
        v = Obj(force=False, action="confirm")
        desktop = dict(app="com.apple.finder", role="AXDesktop")
        for keys, allowed in [
            (["space"], True),
            (["cmd", "space"], True),
            (["return"], False),
            (["cmd", "v"], False),
        ]:
            cmd = Obj(verb="press", args={"keys": keys})
            self.assertEqual(consent(cmd, v, desktop), allowed)
        self.assertFalse(consent(Obj(verb="type", args={"text": "notes"}), v, desktop))

    def test_editor_transport_only_accepts_valid_bounded_content(self):
        import base64
        import runpy
        from pathlib import Path

        remote = runpy.run_path(
            str(Path(__file__).resolve().parents[1] / "scripts/desktop/remote.py")
        )
        for sample, ok in [
            ("第一段\n第二段", True),
            ("A" * 512, True),
            ("A" * 513, False),
            ("a\x00b", False),
            ("a\rreturn", False),
        ]:
            cmd = "editor-text " + base64.b64encode(sample.encode()).decode()
            self.assertEqual(remote["valid"](cmd, direct=True), ok)
            self.assertFalse(remote["valid"](cmd))
        self.assertFalse(remote["valid"]("editor-text ***", direct=True))

    def test_ffmpeg_uses_supported_vfr_flag(self):
        from unittest.mock import patch

        from livestage.osworld_live import video_sync

        for version, options, expected in [
            ("ffmpeg4", b"-vsync method", "-vsync"),
            ("ffmpeg6", b"-fps_mode mode -vsync method", "-fps_mode"),
        ]:
            with patch("subprocess.check_output", return_value=options):
                self.assertEqual(video_sync(version), (expected, "vfr"))
        with patch("subprocess.check_output", return_value=b""):
            with self.assertRaises(RuntimeError):
                video_sync("unknown")


class InputDeadline(unittest.IsolatedAsyncioTestCase):
    async def test_deadline_during_input_consumes_ack_before_grading(self):
        import asyncio

        from livestage.osworld_direct import deliver

        events = []
        sent = asyncio.Event()

        async def send(action):
            events.append(action)
            sent.set()
            await asyncio.sleep(0.01)
            events.append("ack")

        task = asyncio.create_task(deliver(send, "ctrl+s"))
        await sent.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        events.append("grade")
        self.assertEqual(events, ["ctrl+s", "ack", "grade"])


class TargetCheck(unittest.TestCase):
    def test_browser_target_must_be_visible_and_unambiguous(self):
        import runpy
        from pathlib import Path

        classify = runpy.run_path(
            str(Path(__file__).resolve().parents[1] / "scripts/osworld-guest.py")
        )["navigation_target"]
        template = """<desktop-frame><application name="Google Chrome">
        <frame active="true" class="BrowserRootView">
        <page-tab ns:showing="true" xmlns:ns="state" enabled="true" visible="true" class="Tab" size="(256, 41)" screencoord="(98, 27)"/>
        <push-button name="Pay" showing="true" enabled="true" visible="true" size="(30, 20)" screencoord="(210, 45)"/>
        %s</frame></application></desktop-frame>"""
        self.assertEqual(classify(template % "", 200, 45), "browser_tab")
        self.assertIsNone(classify(template % "", 220, 50))
        self.assertIsNone(classify(template % "", 200, 145))
        self.assertIsNone(classify(template % '<dialog showing="true"/>', 200, 45))
        self.assertIsNone(
            classify(template.replace('active="true"', 'active="false"') % "", 200, 45)
        )
        self.assertIsNone(
            classify(template.replace('ns:showing="true"', 'ns:showing="false"') % "", 200, 45)
        )

    def test_web_controls_cannot_impersonate_browser_chrome(self):
        import runpy
        from pathlib import Path

        classify = runpy.run_path(
            str(Path(__file__).resolve().parents[1] / "scripts/osworld-guest.py")
        )["navigation_target"]
        for role, name, cls in [
            ("push-button", "Search", ""),
            ("push-button", "Back", "BackButton"),
            ("page-tab", "Home", "Tab"),
            ("entry", "Address and search bar", "OmniboxViewViews"),
        ]:
            xml = f"""<desktop-frame><application name="Google Chrome"><frame active="true" class="BrowserRootView">
            <document-web showing="true" screencoord="(0, 0)" size="(1024, 768)">
            <{role} name="{name}" class="{cls}" showing="true" enabled="true" visible="true"
            screencoord="(100, 20)" size="(140, 55)"/></document-web></frame></application></desktop-frame>"""
            self.assertIsNone(classify(xml, 120, 40), name)


class GuardedDispatch(unittest.TestCase):
    def test_changed_target_does_not_receive_click(self):
        import io
        import runpy
        from pathlib import Path
        from unittest.mock import Mock, patch

        guest = runpy.run_path(
            str(Path(__file__).resolve().parents[1] / "scripts/osworld-guest.py")
        )
        interact = guest["interact"]
        task = Obj(instruction="Plan a trip", id="017")
        env = Obj(controller=Obj(http_server="http://localhost"), action_history=[])
        execute = Mock()
        requests = Mock()
        requests.get.return_value.json.side_effect = [
            {
                "AT": f"""<desktop-frame><application name="Google Chrome">
                <frame active="true" class="BrowserRootView">
                <page-tab name="{title}" showing="true" enabled="true" visible="true" class="Tab"
                size="(256, 41)" screencoord="(98, 27)"/></frame></application></desktop-frame>"""
            }
            for title in ["First tab", "Replacement tab"]
        ]
        with (
            patch.dict("sys.modules", {"requests": requests}),
            patch.dict(
                interact.__globals__,
                {"reply": Mock()},
            ),
            patch("sys.stdin", io.StringIO('"inspect 120 40"\n"click 120 40"\n')),
        ):
            with self.assertRaisesRegex(RuntimeError, "changed before click"):
                interact(task, env, lambda: "frame", execute)
        execute.assert_not_called()
        self.assertEqual(requests.get.call_count, 2)


class SkydiveLaunch(unittest.TestCase):
    def test_desktop_budget_across_phases_excludes_display_refreshes(self):
        import runpy
        from pathlib import Path

        panel = runpy.run_path(
            str(Path(__file__).resolve().parents[1] / "scripts/osworld-client.py")
        )
        budget = panel["panel_budget"]
        steps = [[0, "click 1 2", ""]] * 498 + [[0, "screen", ""], [0, "ask help", ""]]
        self.assertEqual(budget(1800, 1725, steps, 499), (75, 1))
        self.assertEqual(budget(1800, 1810, steps, 499), (0, 1))
        self.assertEqual(budget(1800, 1725, steps + [[0, "enter", ""]], 499), (75, 0))
        self.assertEqual(budget(600, 1725, steps, 500), (605, 200))

    def test_no_second_agent_or_recording_on_restricted_case(self):
        import runpy
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        batch = runpy.run_path(
            str(Path(__file__).resolve().parents[1] / "scripts/osworld-batch.py")
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "plan.json").write_text("{}")
            ffmpeg = root / "ffmpeg"
            ffmpeg.touch()
            calls = []
            saved = set()

            def invoke(cmd, **kw):
                self.assertIn("skydive", cmd)
                self.assertEqual(cmd[cmd.index("--seconds") + 1], "1800")
                self.assertNotIn("freefall", cmd)
                ids = cmd[cmd.index(root / "skydive-live") + 1 : cmd.index("skydive")]
                saved.update(ids)
                calls.append((ids, "--live" in cmd))
                return Obj(returncode=0)

            def remaining(plan, folder, product, ids, **kw):
                return [i for i in ids if i not in saved]

            args = [
                "batch",
                "--skydive-only",
                "--live",
                str(ffmpeg),
                tmp,
                tmp,
                "test",
                "049",
                "050",
                "051",
            ]
            with (
                patch("sys.argv", args),
                patch.dict(batch["main"].__globals__, {"pending": remaining}),
                patch("subprocess.run", side_effect=invoke),
            ):
                batch["main"]()
                batch["main"]()
            self.assertEqual(calls, [(["049", "051"], True), (["050"], False)])


class GuestSetup(unittest.TestCase):
    def test_chrome_uses_task_tabs_and_preserves_fixture_flags(self):
        import runpy
        from pathlib import Path

        clean = runpy.run_path(
            str(Path(__file__).resolve().parents[1] / "scripts/osworld-guest.py")
        )["clean_browser_launch"]
        args = ["google-chrome", "--remote-debugging-port=1337"]
        self.assertEqual(clean(args), [*args, "--hide-crash-restore-bubble"])
        self.assertEqual(
            clean(args, accessible=True),
            [*args, "--hide-crash-restore-bubble", "--force-renderer-accessibility"],
        )
        self.assertEqual(len(args), 2)
        self.assertEqual(clean(["socat", "tcp:localhost:1337"]), ["socat", "tcp:localhost:1337"])


class DesktopControls(unittest.TestCase):
    def test_scroll_clips_document_without_hiding_browser_tabs(self):
        import runpy
        from pathlib import Path

        module = runpy.run_path(
            str(Path(__file__).resolve().parents[1] / "scripts/osworld-guest.py")
        )
        xml = """<desktop-frame><application name="Google Chrome"><frame active="true" class="BrowserRootView">
        <page-tab showing="true" enabled="true" visible="true" class="Tab" size="(256, 41)" screencoord="(98, 27)"/>
        <document-web showing="true" screencoord="(70, 114)" size="(1850, 966)">
        <link name="Send" showing="true" enabled="true" visible="true" screencoord="(100, 37)" size="(300, 220)"/>
        </document-web></frame></application></desktop-frame>"""
        self.assertEqual(module["navigation_target"](xml, 200, 45), "browser_tab")
        self.assertIsNone(module["navigation_target"](xml, 200, 135))

    def test_long_scroll_is_one_action_with_bounded_native_events(self):
        import runpy
        from pathlib import Path
        from unittest.mock import Mock

        from livestage.osworld_direct import wire

        action = runpy.run_path(
            str(Path(__file__).resolve().parents[1] / "scripts/osworld-guest.py")
        )["action"]
        for delta in (-200, -166, -50, -12, -1, 1, 12, 21, 78, 101, 125, 199, 200):
            result = Obj(command=Obj(verb="scroll"), events=[Obj(x=400, y=360, dx=0, dy=delta)])
            gui = Mock()
            exec(action(wire(result, [], [])), {"g": gui})
            parts = [x.args[0] for x in gui.scroll.call_args_list]
            self.assertLessEqual(abs(sum(parts) * 120 - delta * 40 * 1.5), 60)
            self.assertGreater(sum(parts) * delta, 0)
            self.assertLessEqual(max(map(abs, parts)), 20)
        for dx, dy in ((201, -1000), (-600, 500)):
            result = Obj(command=Obj(verb="scroll"), events=[Obj(x=400, y=360, dx=dx, dy=dy)])
            gui = Mock()
            exec(action(wire(result, [], [])), {"g": gui})
            for method, delta in ((gui.hscroll, -dx), (gui.scroll, dy)):
                parts = [call.args[0] for call in method.call_args_list]
                self.assertEqual(sum(parts), 100 if delta > 0 else -100)
                self.assertLessEqual(max(map(abs, parts)), 20)
        with self.assertRaises(ValueError):
            action("wheel-lines 100 100 0 1000000")

    def test_local_documents_cannot_grant_consent(self):
        import runpy
        from pathlib import Path

        target = runpy.run_path(
            str(Path(__file__).resolve().parents[1] / "scripts/osworld-guest.py")
        )["navigation_target"]
        xml = """<desktop-frame><application name="Google Chrome"><frame active="true" class="BrowserRootView">
        <entry class="OmniboxViewViews" showing="true">localhost:9876</entry>
        <document-web showing="true" screencoord="(70, 114)" size="(1850, 966)">
        <landmark tag="nav"><link name="Home" tag="a" showing="true" enabled="true" visible="true" screencoord="(100, 137)" size="(300, 220)"/>
        </landmark></document-web></frame></application></desktop-frame>"""
        for link in [
            'name="Home"',
            'name="Remove"',
            'name="Home" download="file"',
            'name="Home" onclick="remove()"',
        ]:
            self.assertIsNone(target(xml.replace('name="Home"', link), 120, 150))
        self.assertIsNone(target(xml, 489, 719))


class TaskBudget(unittest.TestCase):
    def test_model_turns_are_shared_across_phases_not_counted_as_clicks(self):
        from livestage.osworld_direct import remaining_budget

        phases = [{"turns": 110, "actions": 321}, {"turns": 42, "actions": 90}]
        self.assertEqual(remaining_budget(3600, 799, phases), (2801, 348))
        self.assertEqual(remaining_budget(3600, 3601, phases), (0, 348))
        self.assertEqual(remaining_budget(3600, 3, [{"turns": 500}]), (3597, 0))
        self.assertEqual(remaining_budget(600, 510, phases), (600, 200))
