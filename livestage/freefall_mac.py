"""Direct, bounded input to the disposable macOSWorld guest."""

import asyncio
import os

from .freefall_profile import LUNA, Screens, settings

KEYS = {
    "tab": "tab",
    "shift+tab": "backtab",
    "space": "space",
    "up": "arrowup",
    "down": "arrowdown",
    "left": "arrowleft",
    "right": "arrowright",
    "control+f2": "menubar",
    "cmd+0": "navigator",
    "cmd+option+0": "inspector",
    "cmd+shift+o": "quickopen",
    "cmd+1": "view1",
    "cmd+2": "view2",
    "cmd+3": "view3",
    "cmd+4": "view4",
    "home": "home",
    "end": "end",
    "f10": "f10",
    "cmd+shift+right": "selectend",
    "cmd+shift+left": "selectstart",
    "cmd+left": "linestart",
    "cmd+right": "lineend",
    "cmd+shift+7": "numberlist",
    "cmd+shift+c": "computer",
    "cmd+i": "info",
    "cmd+tab": "switchapp",
    "cmd+[": "finder-back",
    "cmd+]": "finder-forward",
    "cmd+up": "parent",
    "cmd+down": "child",
    "cmd+x": "cut",
    "cmd+f": "find",
    "cmd+s": "save",
    "cmd+n": "new",
    "cmd+z": "undo",
    "return": "return",
    "enter": "return",
    "esc": "esc",
    "escape": "esc",
    "cmd+a": "select",
    "cmd+c": "copy",
    "cmd+v": "paste",
    "cmd+o": "open",
    "cmd+shift+n": "folder",
    "cmd+,": "settings",
    "cmd+space": "spotlight",
    "cmd+shift+a": "apps",
    "cmd+shift+u": "utilities",
    "cmd+shift+/": "helpmenu",
    "cmd+shift+?": "helpmenu",
    "cmd+control+n": "quickrecord",
    "cmd+l": "location",
    "cmd+shift+g": "goto",
    "cmd+shift+s": "saveas",
    "cmd+shift+5": "capturepanel",
    "cmd+control+esc": "stopcapture",
    "delete": "delete",
    "backspace": "delete",
}


def command(cmd, held=()):
    if held:
        if len(held) != 1 or held[0] not in ("cmd", "shift"):
            return None
        click = command(cmd)
        if click and click.startswith("click "):
            return held[0] + click
        if click and click.startswith("move "):
            return click
        return None
    a = cmd.args
    if cmd.verb == "press":
        keys = a["keys"]
        if len(keys) > 1:
            modifiers = ("cmd", "control", "option", "shift")
            if len(set(keys)) != len(keys) or not set(keys[:-1]) <= set(modifiers):
                return None
            keys = [k for k in modifiers if k in keys[:-1]] + keys[-1:]
        return KEYS.get("+".join(keys))
    if cmd.verb == "type":
        return "text " + a["text"]
    if cmd.verb == "drag":
        return "drag " + " ".join(str(a[k]) for k in ("x1", "y1", "x2", "y2"))
    if cmd.verb == "scroll":
        return None  # Send the native event after Freefall converts pixels to lines.
    elif cmd.verb in ("double", "move"):
        verb = cmd.verb
    elif cmd.verb == "click":
        verb = {
            ("left", 1): "click",
            ("left", 2): "double",
            ("left", 3): "triple",
            ("right", 1): "right",
        }.get((a["button"], a["count"]))
        if not verb:
            return None
    else:
        return None
    return f"{verb} {a['x']} {a['y']}"


APPS = {
    "console",
    "launchpad",
    "activity monitor",
    "archive utility",
    "colorsync utility",
    "system information",
    "automator",
    "calculator",
    "calendar",
    "chess",
    "contacts",
    "dictionary",
    "disk utility",
    "finder",
    "font book",
    "freeform",
    "keynote",
    "maps",
    "music",
    "notes",
    "numbers",
    "pages",
    "preview",
    "quicktime player",
    "quicktime",
    "reminders",
    "safari",
    "script editor",
    "stickies",
    "stocks",
    "system settings",
    "textedit",
    "voice memos",
    "xcode",
}


EDITORS = {
    "com.apple.Notes",
    "com.apple.Stickies",
    "com.apple.TextEdit",
    "com.apple.iWork.Keynote",
    "com.apple.iWork.Pages",
    "com.apple.iWork.Numbers",
}
TEXT_ROLES = {"AXTextField", "AXTextArea", "AXComboBox", "AXSearchField"}


def editor_input(text):
    return 0 < len(text) <= 512 and all(c.isprintable() or c == "\n" for c in text)


def consent(cmd, verdict, field, recording=False, query=None):
    """Scoped consent for navigation on one disposable, host-only guest."""
    if verdict.action != "confirm":
        return False
    if field and field["role"] == "AXSecureTextField":
        return False
    if field and field["app"] == "com.apple.Spotlight" and field["role"] in TEXT_ROLES:
        if cmd.verb == "type":
            return cmd.args["text"].lower() in APPS
        if command(cmd) == "return":
            return query in APPS
    app = field and field["app"]
    role = field and field["role"]
    if verdict.force:
        # The guest rechecks the app and focused editor for every character.
        if app in EDITORS and role in TEXT_ROLES and cmd.verb == "type":
            return editor_input(cmd.args["text"])
        return app == "com.apple.calculator" and cmd.verb == "press" and command(cmd) == "return"
    if role == "AXDesktop":
        return app == "com.apple.finder" and cmd.verb == "press" and command(cmd) in {
            "space", "info", "spotlight", "apps", "utilities", "esc",
            "arrowup", "arrowdown", "arrowleft", "arrowright",
        }
    if app in EDITORS:
        if cmd.verb == "type":
            return role in TEXT_ROLES and editor_input(cmd.args["text"])
        if cmd.verb in {"click", "double", "move", "drag", "scroll"}:
            return True
        if command(cmd) in {
            "copy",
            "paste",
            "cut",
            "save",
            "undo",
            "find",
            "new",
            "numberlist",
            "tab",
            "backtab",
            "select",
            "esc",
            "arrowup",
            "arrowdown",
            "arrowleft",
            "arrowright",
        }:
            return True
        if command(cmd) in {"return", "space", "delete"}:
            return role in TEXT_ROLES
    if app == "com.apple.finder":
        if cmd.verb == "type":
            text = cmd.args["text"]
            return (
                role in TEXT_ROLES
                and 0 < len(text) <= 48
                and all(c.isalnum() or c in " .:-" for c in text)
                and text.isascii()
            )
        if cmd.verb in {"click", "double", "move", "drag", "scroll"}:
            return True
        if command(cmd) == "return" and role in {
            "AXRow",
            "AXCell",
            "AXIcon",
            "AXImage",
            "AXStaticText",
            "AXList",
            "AXOutline",
        }:
            return True
    local = field and field["app"] in {
        "com.apple.AddressBook",
        "com.apple.reminders",
        "com.apple.Notes",
        "com.apple.Stickies",
        "com.apple.TextEdit",
        "com.apple.Dictionary",
        "com.apple.stocks",
    }
    if local and cmd.verb == "type":
        text = cmd.args["text"]
        return field["role"] in {"AXTextField", "AXTextArea", "AXComboBox"} and (
            0 < len(text) <= 48 and text.isascii() and text.isprintable()
        )
    if cmd.verb != "press":
        return False
    wire = command(cmd)
    if local and wire in {"new", "find", "tab", "backtab", "select", "esc"}:
        return True
    if local and wire == "return":
        return field["role"] in {"AXTextField", "AXTextArea", "AXComboBox"}
    if wire in {"spotlight", "apps", "utilities", "helpmenu", "menubar"}:
        return True
    if recording and wire in {"capturepanel", "stopcapture", "quickrecord"}:
        return True
    if not field or field["role"] == "AXSecureTextField":
        return False
    if field["app"] == "com.apple.finder":
        if wire == "return":
            return field["role"] == "AXTextField"
        if wire in {"info", "space", "finder-back", "finder-forward", "parent", "view1", "view2", "view3", "view4"}:
            return True
    if field["app"] == "com.apple.calculator":
        return wire in {"return", "select", "delete", "view1", "view2", "view3", "view4"}
    return field["app"] in {
        "com.apple.finder",
        "com.apple.Spotlight",
        "com.apple.TextEdit",
        "com.apple.Notes",
        "com.apple.Preview",
        "com.apple.iWork.Pages",
        "com.apple.iWork.Keynote",
        "com.apple.iWork.Numbers",
        "com.apple.QuickTimePlayerX",
    } and wire in {
        "tab",
        "backtab",
        "arrowup",
        "arrowdown",
        "arrowleft",
        "arrowright",
        "select",
        "find",
        "open",
        "esc",
    }


async def drive(task, grab, send, focus, stats, *, recording=False, macarena=False):
    from freefall.act.executor import Executor
    from freefall.act.quartz import DryRunBackend
    from freefall.brain import Brain, BrainConfig
    from freefall.capture.ring import FrameRing
    from freefall.clock import SessionClock
    from freefall.providers.openai_responses import OpenAIResponses
    from freefall.safety.gate import SafetyGate
    from freefall.safety.killswitch import KillSwitch

    if macarena:
        from freefall.brain import loop
        from freefall.config import Config

        from .macarena import LEX_PLANNER

        cfg = Config()
        if (cfg.fps, cfg.max_edge, cfg.frames_per_turn) != (4, 1280, 1):
            raise ValueError("Unexpected MacArena capture settings")
        loop.DECIDE_TIMEOUT_S = 30
        route = {"base_url": os.environ["OPENAI_BASE_URL"]}
    else:
        cfg = settings(desktop=True)
        route = {}
    clock, ring, stop = SessionClock(), FrameRing(), KillSwitch()
    from freefall.decide.openai_decisions import OpenAIDecisions

    from .osworld_live import osworld_decider, osworld_planner

    class Diagnostics:
        def event(self, kind, **fields):
            if kind == "blank_turn":
                stats.setdefault("blank_turns", []).append(fields)
            elif kind == "decision_failure":
                stats.setdefault("decision_failures", []).append(fields)

    diagnostics = Diagnostics()
    d = osworld_decider(OpenAIDecisions, diagnostics)(**route)
    screens = Screens(grab, ring, clock, cfg)
    stats.update(capture=screens.stats, confirmations=[], unsupported=[])

    class GuestGate(SafetyGate):
        async def _ask_risk(self, question, text, images):
            if not macarena:
                return await super()._ask_risk(question, text, images)
            async with asyncio.timeout(self.timeout_s):
                answers = await d.decide([question], text=text, images=images)
            return answers, d.name

        async def assess(self, cmd, frame=None, context="", **kw):
            if cmd.verb in ("press", "type"):
                target = await focus()
                if target and not kw.get("targets"):
                    kw.update(app=target["app"], targets=[target])
            return await super().assess(cmd, frame, context, **kw)

    query = None

    async def confirm(cmd, v):
        field = await focus()
        ok = consent(cmd, v, field, recording, query)
        stats["confirmations"].append([cmd.verb, ok])
        stats.setdefault("confirmation_details", []).append(
            {
                "operation": command(cmd) if cmd.verb == "press" else cmd.verb,
                "app": field["app"] if field else None,
                "forced": bool(v.force),
                "role": field["role"] if field else None,
            }
        )
        return ok

    class GuestExecutor(Executor):
        async def _post_events(self, res):
            nonlocal query
            # Keep modifier state in the official executor. Only the individual
            # Finder click carries the flag, so a failed RPC cannot stick a key.
            if (res.command.verb == "hold" and res.command.args["key"] in ("shift", "cmd")) or (
                res.command.verb == "release" and res.command.args["key"] in ("shift", "cmd", "all")
            ):
                query = None
                return await super()._post_events(res)
            if res.command.verb == "wait":
                return await super()._post_events(res)
            if res.command.verb == "scroll" and not self.held.keys:
                event = next(e for e in res.events if e.kind == "scroll")
                wire = f"wheel {int(event.x)} {int(event.y)} {event.dx} {event.dy}"
            else:
                wire = command(res.command, self.held.keys)
            query = None
            target = await focus() if res.command.verb == "type" else None
            if wire and target and target["app"] in EDITORS and res.command.verb == "type":
                import base64

                text = res.command.args["text"]
                if target["role"] not in TEXT_ROLES or not editor_input(text):
                    wire = None
                else:
                    wire = "editor-text " + base64.b64encode(text.encode()).decode()
            if not wire or stop.stopped or not await send(wire):
                stats["unsupported"].append(res.command.verb)
                if res.command.verb == "press":
                    stats.setdefault("unsupported_keys", []).append(res.command.args["keys"])
                res.error = "Unsupported guest operation"
                return
            if target and target["app"] == "com.apple.Spotlight":
                query = res.command.args["text"].lower()
            await screens.sample()

    brain = Brain(
        provider=osworld_planner(OpenAIResponses, diagnostics)(
            LEX_PLANNER if macarena else LUNA, api_key=os.environ["OPENAI_API_KEY"], **route
        ),
        decider=d,
        ring=ring,
        executor=GuestExecutor(DryRunBackend(), clock, stop, live=True),
        gate=GuestGate(
            d,
            live=True,
            confirmations=False,
            confirm=confirm,
            **({"timeout_s": 30} if macarena else {}),
        ),
        clock=clock,
        killswitch=stop,
        config=BrainConfig(
            max_turns=60 if macarena else 25,
            max_seconds=1800 if macarena else 100,
            max_tokens=4096,
            dry_run=False,
        ),
        printer=lambda _: None,
    )
    async with screens.running():
        try:
            result = await asyncio.wait_for(brain.run(task), 1800 if macarena else 105)
            if macarena:
                stats["turns"] = result.turns
        except TimeoutError:
            return "timeout"
        if result.status == "error":
            from .freefall_profile import terminal_outcome

            return terminal_outcome(result.error or "")
        return result.status
