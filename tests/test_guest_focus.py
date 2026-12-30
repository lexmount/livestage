import io
import json
import runpy
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).parents[1] / "scripts"
GUEST = runpy.run_path(str(SCRIPTS / "osworld-guest.py"))


class FocusTests(unittest.TestCase):
    def test_calc_editor_and_ambiguous_focus(self):
        choose = runpy.run_path(str(SCRIPTS / "osworld-focus.py"))["choose"]
        editor, sheet = ("paragraph",), ("sheet",)
        self.assertEqual(choose([sheet, editor]), editor)
        self.assertEqual(choose([sheet]), sheet)
        for hits in [[], [editor, editor], [sheet, ("text",)]]:
            self.assertIsNone(choose(hits))

    def test_active_control_in_chrome_and_document_viewer(self):
        focused = runpy.run_path(str(SCRIPTS / "osworld-focus.py"))["focused_control"]
        at = SimpleNamespace(
            STATE_FOCUSED=1,
            STATE_ENABLED=2,
            STATE_VISIBLE=3,
            STATE_EDITABLE=4,
            STATE_SINGLE_LINE=5,
            STATE_SHOWING=6,
            DESKTOP_COORDS=0,
        )

        class Node(list):
            def __init__(self, role, *children, active=False):
                super().__init__(children)
                self.name = ""
                self.path = role
                self.childCount = len(children)
                self.getRoleName = lambda: role
                self.getState = lambda: SimpleNamespace(contains=lambda flag: flag != 1 or active)
                self.queryComponent = lambda: SimpleNamespace(getExtents=lambda _: (1, 2, 80, 24))
                self.getAttributes = lambda: ["class:OmniboxViewViews"]

        page = Node("text", active=True)
        page.name = "page-label-entry"
        self.assertEqual(focused(page, "Evince", (), at)[1], "AXTextField")
        page.name = "annotation"
        with self.assertRaises(ValueError):
            focused(page, "Evince", (), at)

        def read(bar, *fields):
            window = Node("frame", None, Node("document web", *fields), Node("tool bar", bar))
            return focused(window, "Google Chrome", (), at)

        entry = Node("entry", active=True)
        secret = Node("password text", active=True)
        # The page can retain its focused state when the real address bar opens.
        self.assertEqual(read(entry, secret)[0], "address")
        self.assertEqual(read(None, entry, Node("password text"))[0], "entry")
        # A web page using the same class name is not the native omnibox.
        self.assertEqual(read(None, Node("tool bar", entry))[0], "entry")
        self.assertIsNone(read(None, entry, entry))
        for blocked in [secret, Node("push button", active=True), Node("dialog")]:
            with self.assertRaises(ValueError):
                read(None, blocked)

    def test_recheck_before_posting_enter(self):
        interact = GUEST["interact"]
        task = SimpleNamespace(id="001", instruction="Search")
        stamp = "a" * 64
        for second, expected in [({"stamp": stamp}, 1), ({"stamp": "b" * 64}, 0), (None, 0)]:
            with self.subTest(second=second):
                gui = Mock()
                replies = []
                env = SimpleNamespace(action_history=[], evaluate=lambda: 0)
                messages = ["focus", dict(key="enter", stamp=stamp), "grade"]
                source = io.StringIO("".join(json.dumps(v) + "\n" for v in messages))
                states = iter([{"stamp": stamp}, second])

                def execute(code, states=states):
                    out = io.StringIO()
                    with redirect_stdout(out):
                        exec(code, {"read": lambda: next(states), "json": json})
                    return out.getvalue()

                with (
                    patch("sys.stdin", source),
                    patch("time.sleep"),
                    patch.dict("sys.modules", pyautogui=gui),
                    patch.dict(interact.__globals__, reply=replies.append, focus_source=lambda: ""),
                ):
                    interact(task, env, lambda: "image", execute)
                self.assertEqual(len(gui.mock_calls), expected)
                self.assertEqual(replies[-1]["actions"], expected)
                self.assertEqual(replies[1]["focus"]["stamp"], stamp)
