"""Run the Freefall brain against the guest display and GUI input channel."""

import asyncio
import base64
import hashlib
import io
import json
import os
import time

from .freefall_profile import LUNA, REV, Screens, desktop_revision, settings, terminal_outcome
from .osworld_live import (
    UNMAPPED_KEY,
    guest_keyboard,
    guest_modifiers,
    osworld_brain,
    osworld_decider,
    osworld_planner,
)


def point(event):
    if not (0 <= event.x < 1280 and 0 <= event.y < 720):
        raise ValueError("Pointer outside Ubuntu display")
    return f"{int((int(event.x) + 0.5) * 1.5)} {int((int(event.y) + 0.5) * 1.5)}"


def wheel_ticks(lines):
    # 40 screenshot pixels per Freefall line, 1.5x guest scale and
    # 120 desktop pixels per X11 wheel notch in Chromium.
    return (1 if lines > 0 else -1) * ((abs(lines) + 1) // 2)


def wire(result, allowed, held):
    cmd = result.command
    keys = sorted(guest_modifiers(held))
    if cmd.verb in ("type", "press"):
        return guest_keyboard(result.events, allowed, keys)
    if cmd.verb == "scroll" and not keys:
        e = result.events[-1]
        dx, dy = wheel_ticks(e.dx), wheel_ticks(e.dy)
        if max(abs(dx), abs(dy)) <= 20:
            return f"wheel {point(e)} {dx} {dy}"
        if max(abs(e.dx), abs(e.dy)) <= 100:
            return f"wheel-lines {point(e)} {dx} {dy}"
        return None
    if cmd.verb == "move" and not keys:
        return "hover " + point(result.events[0])
    prefix = "with " + "+".join(keys) + " " if keys else ""
    if cmd.verb == "drag":
        return prefix + "drag " + point(result.events[0]) + " " + point(result.events[-1])
    if cmd.verb in ("click", "double"):
        button = cmd.args.get("button", "left")
        count = 2 if cmd.verb == "double" else cmd.args.get("count", 1)
        verb = {("left", 1): "click", ("left", 2): "double", ("right", 1): "rightclick"}.get(
            (button, count)
        )
        if verb:
            return prefix + verb + " " + point(result.events[0])
    return None


def image_bytes(frame):
    from PIL import Image

    with Image.open(io.BytesIO(base64.b64decode(frame, validate=True))) as image:
        if image.size != (1920, 1080):
            raise ValueError("Unexpected OSWorld geometry")
        buf = io.BytesIO()
        image.resize((1280, 720), Image.Resampling.LANCZOS).save(buf, format="PNG")
        return buf.getvalue()


async def deliver(send, action):
    # Grade uses the same ordered channel. Drain an in-flight input and save its
    # frame before forwarding a deadline cancellation to the phase controller.
    pending = asyncio.create_task(send(action))
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError:
        await pending
        raise


def remaining_budget(seconds, elapsed, phases):
    """The extended run shares model turns and acting time across all phases."""
    if seconds == 3600:
        return max(0, seconds - elapsed), max(0, 500 - sum(p["turns"] for p in phases))
    return seconds, 200


async def drive(
    first,
    feed,
    rpc,
    work,
    steps,
    offset,
    total,
    observations,
    approvals,
    telemetry,
    tokens,
    uid,
    live,
    seconds,
):
    from freefall.act.executor import Executor
    from freefall.act.quartz import DryRunBackend
    from freefall.brain import Brain, BrainConfig
    from freefall.capture.ring import FrameRing
    from freefall.clock import SessionClock
    from freefall.decide.openai_decisions import OpenAIDecisions
    from freefall.providers.openai_responses import OpenAIResponses
    from freefall.safety.gate import SafetyGate
    from freefall.safety.killswitch import KillSwitch

    extended = seconds == 3600
    seconds, turns = remaining_budget(seconds, total, observations)
    if not seconds:
        return "timeout"
    if not turns:
        return "max_turns"
    start = time.monotonic()
    clock, ring, stop = SessionClock(), FrameRing(), KillSwitch()
    endpoint = os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1"
    decider = osworld_decider(OpenAIDecisions, telemetry)(base_url=endpoint)
    latest = first["frame"]
    count = 0
    failure = []

    async def grab():
        return await asyncio.to_thread(image_bytes, (feed.latest if live else None) or latest)

    screens = Screens(grab, ring, clock, settings(desktop=True))
    screens.stats["turns"] = 0
    observations.append(screens.stats)

    async def send(action):
        nonlocal latest, count
        response = await rpc(action)
        latest = response["frame"]
        frame = base64.b64decode(latest, validate=True)
        (work / f"{len(steps):03}.jpg").write_bytes(frame)
        steps.append(
            [round(total + time.monotonic() - start, 3), action, hashlib.sha256(frame).hexdigest()]
        )
        if not action.startswith("ask "):
            count += 1
        print(uid, len(steps), action.split()[0], flush=True)
        await screens.sample()
        return response

    async def confirm(cmd, v):
        # Only the blind-click fallback can request independent target verification.
        target = None
        if (
            v.action == "confirm"
            and v.force
            and not stop.stopped
            and v.reason == "no element table: this click may press Send, Submit or Pay"
            and cmd.verb == "click"
            and cmd.args.get("button", "left") == "left"
            and cmd.args.get("count", 1) == 1
            and "x" in cmd.args
            and "y" in cmd.args
        ):
            from types import SimpleNamespace

            coords = point(SimpleNamespace(x=cmd.args["x"], y=cmd.args["y"]))
            target = (await deliver(rpc, "inspect " + coords))["target"]
            with (work / "inspections.jsonl").open("a") as log:
                print(json.dumps([len(steps), coords, target]), file=log)
        with (work / "gate.jsonl").open("a") as log:
            print(json.dumps([len(steps), cmd.verb, v.reason, target]), file=log)
        ok = (
            v.action == "confirm"
            and (
                not v.force
                or target in {"browser_tab", "navigation", "search_field"}
            )
            and not stop.stopped
            and cmd.verb
            in {"click", "double", "move", "drag", "scroll", "type", "press", "hold", "release"}
        )
        approvals.append([len(steps), cmd.verb, ok])
        with (work / "approval-reasons.jsonl").open("a") as log:
            print(json.dumps([len(steps), cmd.verb, ok, bool(v.force)]), file=log)
        return ok

    class GuestExecutor(Executor):
        async def _post_events(self, res):
            cmd = res.command
            if cmd.verb == "wait" or (
                cmd.verb in ("hold", "release")
                and cmd.args["key"] in ("cmd", "shift", "control", "option", "all")
            ):
                return await super()._post_events(res)
            if stop.stopped or (not extended and count >= 200):
                res.error = "Execution budget exhausted"
                stop.trigger("step limit")
                return
            action = wire(res, first["keyboard"], self.held.keys)
            before = len(steps)
            if action is None:
                with (work / "unsupported.jsonl").open("a") as log:
                    print(
                        json.dumps(
                            [
                                before,
                                cmd.verb,
                                sorted(self.held.keys),
                                [res.events[-1].dx, res.events[-1].dy]
                                if cmd.verb == "scroll"
                                else None,
                            ]
                        ),
                        file=log,
                    )
                res.error = UNMAPPED_KEY
            else:
                try:
                    await deliver(send, action)
                except Exception as exc:
                    failure.append(exc)
                    raise
            with (work / "executor.jsonl").open("a") as log:
                print(json.dumps([before, cmd.verb, bool(res.error), len(steps)]), file=log)
            if not extended and count >= 200:
                stop.trigger("step limit")

    class TaskBrain(osworld_brain(Brain)):
        async def _turn(self, turn):
            screens.stats["turns"] += 1
            return await super()._turn(turn)

    request = first["instruction"]
    if first.get("interactive"):
        request += " If clarification is necessary, ask the user a question."
    async with screens.running():
        try:
            async with asyncio.timeout(seconds):
                while True:
                    brain = TaskBrain(
                        provider=osworld_planner(OpenAIResponses, telemetry)(
                            LUNA, base_url=endpoint
                        ),
                        decider=decider,
                        ring=ring,
                        executor=GuestExecutor(DryRunBackend(), clock, stop, live=True),
                        gate=SafetyGate(
                            decider,
                            live=True,
                            confirmations=False,
                            confirm=confirm,
                            platform="linux",
                        ),
                        clock=clock,
                        telemetry=telemetry,
                        killswitch=stop,
                        config=BrainConfig(
                            max_turns=turns,
                            max_seconds=seconds,
                            max_tokens=tokens,
                            platform="linux",
                            dry_run=False,
                        ),
                        printer=lambda _: None,
                    )
                    if extended and desktop_revision() == REV:
                        brain.hints.append(
                            "For multi-step tasks, use note to keep facts and progress across "
                            "screens. Only the last 12 commands are shown. If navigation repeats "
                            "without progress, switch strategy. Check the saved result before done."
                        )
                    result = await brain.run(request)
                    if extended:
                        turns -= result.turns
                    if failure:
                        raise failure[0]
                    if not extended and count >= 200:
                        return "step_limit"
                    if result.status == "error":
                        return terminal_outcome(result.error or "")
                    if result.status == "asked" and first.get("interactive") and result.summary:
                        if turns <= 0 or result.turns == 0:
                            return "max_turns"
                        answer = await deliver(send, "ask " + result.summary)
                        request += (
                            "\nQuestion: " + result.summary + "\nUser reply: " + answer["answer"]
                        )
                        continue
                    if result.status == "stopped" and any(
                        " (denied: " in msg for msg in brain.confirmed
                    ):
                        return "unconfirmed" if approvals and not approvals[-1][2] else "denied"
                    return result.status
        except TimeoutError:
            if time.monotonic() - start < seconds:
                raise
            return "timeout"
