"""Present the same isolated OSWorld display to the two Mac products."""

import argparse
import asyncio
import base64
import contextlib
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

from livestage.osworld import DIRECT_INTERFACE, REVISION, check_checkout, numeric_score, pending
from livestage.osworld_live import (
    PLANNER_POLICY,
    DesktopFeed,
    compatible_planner,
    freefall_display,
    guest_modifiers,
    relay_input,
)
from livestage.worker import device_lock

here = Path(__file__).resolve().parent


def connection_errors(start, end):
    # Inspect only network errors from this Skydive session. Keep no message text.
    codes = ("-1001", "-1005", "-1200")
    conditions = " OR ".join(f'eventMessage CONTAINS "{code}"' for code in codes)

    def stamp(t):
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))

    output = subprocess.check_output(
        [
            "/usr/bin/log",
            "show",
            "--style",
            "compact",
            "--start",
            stamp(start),
            "--end",
            stamp(end),
            "--predicate",
            f'process == "Skydive" AND ({conditions})',
        ],
        text=True,
        timeout=30,
        stderr=subprocess.DEVNULL,
    )
    return Counter(re.findall(r"-(?:1001|1005|1200)\b", output))


def check_connection(status, steps, start, end, read_errors=connection_errors):
    if status == "timeout" and not steps:
        errors = read_errors(start, end)
        if errors:
            raise ConnectionError(
                f"Skydive timed out without input during network errors: {dict(errors)}"
            )


def judge(a, request):
    check_checkout(a.checkout, REVISION)
    result = subprocess.run(
        [a.judge_python, "-I", here / "osworld-judge.py", a.checkout],
        input=json.dumps(request),
        text=True,
        capture_output=True,
        timeout=180,
    )
    if result.returncode:
        raise RuntimeError("Official evaluation backend failed")
    return json.loads(result.stdout)


def guest_pixels(cmd):
    """Browser offsets may round to the far edge at fractional zoom."""
    match = re.fullmatch(
        r"(click|double|rightclick|hover|scrollup|scrolldown|drag)((?: -?\d+){2,4})", cmd
    )
    if not match:
        return cmd
    coords = list(map(int, match[2].split()))
    if len(coords) != (4 if match[1] == "drag" else 2):
        raise ValueError("Invalid pointer event")
    pixels = [
        str(max(0, min(n, limit - 1))) for n, limit in zip(coords, (1920, 1080) * 2, strict=False)
    ]
    return " ".join([match[1], *pixels])


def panel_budget(seconds, elapsed, steps, offset):
    if seconds == 1800:
        used = sum(cmd != "screen" for _, cmd, _ in steps)
        return max(0, seconds - elapsed), max(0, 500 - used)
    return 605, max(0, 200 - (len(steps) - offset))


def panel(live=False):
    template = (here / "desktop/remote.html").read_text()
    events = (
        template[template.index("<script>") :]
        .replace("1024", "1920")
        .replace("768", "1080")
        .replace('"up "', '"scrollup "')
        .replace('"down "', '"scrolldown "')
    )
    if live:
        # Let the stream own the image even if a command reply arrives late.
        paint = 'img.src="data:image/jpeg;base64,"+data;await img.decode();'
        if events.count(paint) != 1:
            raise ValueError("Unexpected screenshot handler")
        events = events.replace(paint, "")
    keys = "enter tab esc backspace delete ctrl+a ctrl+c ctrl+v ctrl+s ctrl+z ctrl+l ctrl+o ctrl+f ctrl+t ctrl+w alt+tab up down left right super".split()
    return (
        """<!doctype html><meta charset="utf-8"><title>LiveStage · Ubuntu</title>
<style>body{font:15px system-ui;margin:6px} img{width:min(100%, calc((100vh - 172px)*16/9));display:block;margin:auto;cursor:crosshair}button,input{padding:5px}#goal{max-height:75px;overflow:auto;white-space:pre-wrap}#finish{background:#185336;color:white}</style>
<div id="goal"></div><img alt="Ubuntu desktop" draggable="false">
<input placeholder="Text for Ubuntu"><button id="send">Send text</button><button data-key="screen">Refresh</button>
<button id="finish">Finish</button><span id="status"></span><br>"""
        + "".join(f'<button data-key="{k}">{k}</button>' for k in keys)
        + events
        + """<script>img.oncontextmenu=e=>{e.preventDefault();act("rightclick "+Math.floor(e.offsetX*1920/img.clientWidth)+" "+Math.floor(e.offsetY*1080/img.clientHeight))}</script>"""
    )


async def confirm_guest(page, action):
    """Only the network-blocked headless OSWorld page can receive consent."""
    return (
        action == "confirm"
        and page.url == "about:blank"
        and page.context.pages == [page]
        and await page.evaluate("""() => !window.done && window.frames.length === 0 &&
            document.title === 'LiveStage · Ubuntu' &&
            document.querySelector('img')?.src.startsWith('data:image/jpeg;base64,')""")
    )


class DecisionCounts:
    """Keep decision outcomes without prompts, screenshots or model responses."""

    def __init__(self):
        self.counts = Counter()
        self.blanks = []

    def event(self, type_, **fields):
        if type_ == "blank_turn":
            self.blanks.append(fields)
        elif type_ == "decision_failure":
            reason = fields["reason"]
            self.counts[reason] += 1
            if fields["retry"]:
                self.counts["retries"] += 1
            print("Decision request", reason, fields["elapsed_ms"], "ms", flush=True)
        elif type_ in {"decision_error", "decider_fallback"}:
            self.counts["errors"] += 1
        elif type_ == "decision":
            for answer in fields["answers"]:
                if answer["name"] in ("needs_replan", "step_done"):
                    self.counts[answer["name"]] += 1
                    if answer["name"] == "needs_replan" and (answer.get("probability") or 0) >= 0.6:
                        self.counts["replan_requested"] += 1


async def run_freefall(free, page, instruction, **options):
    try:
        return await free(page, instruction, **options)
    except RuntimeError as exc:
        if options.get("linux") and str(exc).startswith("Planner error: "):
            from livestage.freefall_profile import terminal_outcome

            return terminal_outcome(str(exc).removeprefix("Planner error: "))
        # A terminal provider limit still leaves a desktop the evaluator can grade.
        if (
            str(exc)
            == "Planner error: OpenAI Responses: response.incomplete: {'reason': 'max_messages'}"
        ):
            return "message_limit"
        raise


async def wait_host(host):
    """Wait out transport outages before allocating a fresh task directory."""
    for attempt in range(5):
        result = await asyncio.to_thread(
            subprocess.run,
            [
                "ssh",
                "-T",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=8",
                "-o",
                "ServerAliveInterval=15",
                "--",
                host,
                "cd acttempo/osworld-v21 && test -x v21/.venv/bin/python && test -f osworld-host.sh && DOCKER_CONTEXT=rootless docker inspect -f '{{.State.Running}}' acttempo21-caddy-1 | grep -qx true && DOCKER_CONTEXT=default docker info >/dev/null",
            ],
            env={"PATH": os.defpath, "HOME": str(Path.home())},
            timeout=30,
        )
        if result.returncode == 0:
            return
        if result.returncode != 255:
            raise RuntimeError("Check OSWorld host services before resuming")
        if attempt == 4:
            raise ConnectionError("OSWorld host unavailable after five attempts")
        print("SSH unavailable, waiting before next trial", flush=True)
        await asyncio.sleep(30)


class SessionEnd:
    """Require a running session followed by a stable return to the idle composer."""

    def __init__(self):
        self.active = False
        self.idle = None

    def observe(self, state, now, last_input):
        if state == "active":
            self.active = True
        if state != "idle" or not self.active or last_input is None:
            self.idle = None
            return False
        if self.idle is None or last_input > self.idle:
            self.idle = now
        return now - self.idle >= 15


def stop_phase(work, launch):
    marker = work / "skydive.active"
    if marker.exists():
        launch("stop")
        marker.unlink()


async def pipeline(ids, trial):
    """Allow one clean VM to boot while the previous desktop is still in use."""
    import traceback

    failed = []

    async def attempt(uid, gate, prepare, finished):
        try:
            await trial(uid, gate, prepare, finished)
        except Exception:
            traceback.print_exc()
            failed.append(uid)
        # A failed preboot must not let its successor bypass an active trial.
        await gate.wait()
        finished.set()
        prepare.set()

    gate = asyncio.Event()
    gate.set()
    async with asyncio.TaskGroup() as group:
        for uid in ids:
            prepare, finished = asyncio.Event(), asyncio.Event()
            group.create_task(attempt(uid, gate, prepare, finished))
            await prepare.wait()
            gate = finished
    return failed


async def run(a, uid, gate, prepare, released):
    if not a.official:
        from playwright.async_api import async_playwright

        sys.path.insert(0, str(a.launcher.resolve().parent))
        import ubuntu_executor as remote

    pilot = getattr(a, "pilot", None)
    plan = json.loads(a.plan.read_bytes())
    shared = a.product == "skydive" and getattr(a, "seconds", 600) == 1800
    rules = None
    if shared:
        manifest = json.loads((here.parent / "docs/next-run.json").read_bytes())
        b = manifest["benchmarks"]["osworld-v21"]
        if (
            a.seconds != b["seconds_per_task"]
            or b["inputs_per_task"] != 500
            or bool(a.live) == (uid in b["no_live_capture"])
        ):
            raise ValueError("Unexpected desktop budget or display policy")
        rules = dict(
            task_seconds=a.seconds,
            task_inputs=500,
            network="online" if uid in b["online"] else "offline",
            routes={role: manifest["routes"][role] for role in ("simulator", "judge")},
        )
        if not os.getenv("DEEPSEEK_API_KEY"):
            raise RuntimeError("Set DEEPSEEK_API_KEY for the shared evaluation protocol")
    elif not os.getenv("OPENAI_API_KEY"):
        raise RuntimeError("Set OPENAI_API_KEY for the OSWorld evaluator")
    trial = next(t for t in plan["trials"] if t["id"] == uid and t["product"] == a.product)
    if not (uid.isascii() and uid.isdigit() and len(uid) == 3):
        raise ValueError("Invalid OSWorld task ID")
    out = a.output.resolve() / a.product / uid
    out.mkdir(parents=True, exist_ok=True)
    index = out / "result.json"
    previous = index.read_bytes() if index.exists() else None
    if previous and not pending(plan, a.output, a.product, [uid], confirm_guest=a.confirm_guest):
        raise RuntimeError("Already evaluated")
    if a.live and a.record_video:
        from livestage.osworld_live import video_sync

        video_sync(a.live)
    if a.host == "local":
        check_checkout(a.checkout, REVISION)
        if not a.official or not sys.platform.startswith("linux"):
            raise ValueError("Local execution requires the Ubuntu Freefall worker")
        host_root = a.checkout.resolve().parent
        for script in () if pilot else ("osworld-host.sh", "osworld-guest.py"):
            if (host_root / script).read_bytes() != (here / script).read_bytes():
                raise ValueError(f"Install the matching {script} on the OSWorld host")
    else:
        await wait_host(a.host)
    work = Path(tempfile.mkdtemp(dir=out))
    sky = a.product == "skydive"

    def launch(name):
        return subprocess.check_output(
            [a.launcher.resolve(), name],
            cwd=work,
            env=dict(remote.ENV, LIVESTAGE_FOREGROUND=os.getenv("LIVESTAGE_FOREGROUND", "")),
            text=True,
            timeout=15,
        ).strip()

    standby = not gate.is_set()
    env = {"PATH": os.defpath, "HOME": str(Path.home())}
    flags = dict(
        OSWORLD_STANDBY=str(int(standby)),
        OSWORLD_LOCAL_JUDGE="1",
        OSWORLD_LIVE=str(int(bool(a.live))),
    )
    if a.host == "local":
        command = ["bash", "osworld-host.sh", uid]
        if pilot:
            command[1] = str(here / "osworld-host.sh")
            env["LEX_NETWORK"] = pilot["network"]
        env.update(flags)
        env["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
    else:
        if shared:
            flags["LEX_NETWORK"] = rules["network"]
        assignments = " ".join(f"{k}={v}" for k, v in flags.items())
        command = [
            "ssh",
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "ServerAliveInterval=15",
            "--",
            a.host,
            f"cd acttempo/osworld-v21 && {assignments} bash osworld-host.sh {uid}",
        ]
    proc = await asyncio.create_subprocess_exec(
        *command,
        env=env,
        cwd=host_root if a.host == "local" else None,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=open(work / "env.log", "wb"),
        limit=64 * 1024**2,
    )

    feed = DesktopFeed()
    receiver = asyncio.create_task(feed.pump(proc.stdout))
    recordings = []
    observations = []
    decisions = DecisionCounts()

    async def read(timeout):
        while True:
            response = await asyncio.wait_for(feed.replies.get(), timeout)
            if response is None:
                raise RuntimeError(f"Guest ended, see {work}/env.log")
            if "model_request" not in response:
                return response
            request = response["model_request"]
            if pilot or shared:
                from livestage.lex_pilot import backend

                answer = await asyncio.to_thread(
                    backend, request, routes=rules["routes"] if shared else None
                )
            else:
                answer = await asyncio.to_thread(judge, a, request)
            print(uid, "official model", request["kind"], flush=True)
            proc.stdin.write((json.dumps(answer) + "\n").encode())
            await proc.stdin.drain()

    async def rpc(msg):
        proc.stdin.write((json.dumps(msg) + "\n").encode())
        await proc.stdin.drain()
        # Official graders can run 1,200-second compute jobs in the guest.
        return await read(2700 if msg == "grade" else 120)

    try:
        if standby:
            print(uid, "preboot", flush=True)
            await gate.wait()
            proc.stdin.write(b"begin\n")
            await proc.stdin.drain()
        version = launch("version") if sky else "gpt-6-luna" if a.official else remote.MODEL
        # Some fixtures allow a ten-minute install followed by a 90 s service warmup.
        first = await read({"047": 3800, "061": 4500}.get(uid, 1200))
        if sky:
            # Begin the next fresh guest now. Its first screenshot is taken
            # only after the previous agent releases the foreground.
            prepare.set()
        steps = []
        total = 0.0
        phases = []
        approvals = []

        async def run_phase(first):
            offset = len(steps)
            if first["id"] != uid:
                raise ValueError("Guest task does not match trial")
            if a.live:
                first["frame"] = await feed.visible_start(first["frame"])
            print(uid, "ready", flush=True)
            (work / ("initial.jpg" if not phases else f"phase-{len(phases) + 1}.jpg")).write_bytes(
                base64.b64decode(first["frame"])
            )
            if a.official:
                from livestage.osworld_direct import drive

                capture = (
                    feed.capture(
                        None,
                        work / f"desktop-{len(phases)}.mp4",
                        a.live if a.record_video else None,
                        recordings,
                    )
                    if a.live
                    else contextlib.nullcontext()
                )
                # The VM launcher already inherited the host environment.
                # Only the single-guest pilot process uses a private home.
                from livestage.lex_pilot import guest_home

                home = guest_home(work) if pilot else contextlib.nullcontext()
                with home:
                    async with capture:
                        start = time.monotonic()
                        status = await drive(
                            first,
                            feed,
                            rpc,
                            work,
                            steps,
                            offset,
                            total,
                            observations,
                            approvals,
                            decisions,
                            a.tokens,
                            uid,
                            bool(a.live),
                            a.seconds,
                            **({"pilot": pilot} if pilot else {}),
                        )
                    return status, time.monotonic() - start
            failure = []
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(
                    channel="chrome", headless=not sky, env=dict(remote.ENV)
                )
                page = await browser.new_page(
                    viewport={"width": 1100, "height": 800},
                    accept_downloads=False,
                    service_workers="block",
                )
                await page.context.route("**/*", lambda r: r.abort())
                await page.context.route_web_socket("**/*", lambda w: w.close())

                modifiers = set()

                async def act(source, cmd):
                    try:
                        if (
                            source["frame"] != page.main_frame
                            or page.url != "about:blank"
                            or page.context.pages != [page]
                        ):
                            raise ValueError("Left page")
                        if (
                            time.monotonic() >= deadline
                            or not panel_budget(a.seconds, total, steps, offset)[1]
                        ):
                            return None
                        cmd = guest_pixels(cmd)
                        if modifiers and cmd.split()[0] in {
                            "click",
                            "double",
                            "rightclick",
                            "drag",
                        }:
                            cmd = "with " + "+".join(sorted(modifiers)) + " " + cmd
                        result = await rpc(cmd)
                        if cmd.startswith("ask "):
                            await page.evaluate(
                                "answer=>{document.querySelector('#answer').textContent=answer}",
                                result["answer"],
                            )
                            with (work / "dialog.jsonl").open("a") as log:
                                print(json.dumps([cmd[4:], result["answer"]]), file=log)
                        jpg = base64.b64decode(result["frame"], validate=True)
                        (work / f"{len(steps):03}.jpg").write_bytes(jpg)
                        steps.append(
                            [
                                round(total + time.monotonic() - start, 3),
                                cmd,
                                hashlib.sha256(jpg).hexdigest(),
                            ]
                        )
                        print(uid, len(steps), cmd.split()[0], flush=True)
                        return True if a.live else result["frame"]
                    except Exception as ex:
                        failure.append(ex)
                        raise

                await page.expose_binding("remote", act)
                await page.set_content(panel(bool(a.live)))
                await page.evaluate(
                    """async r=>{document.querySelector('#goal').textContent=r.instruction;img.src='data:image/jpeg;base64,'+r.frame;await img.decode()}""",
                    first,
                )
                if first.get("interactive"):
                    await page.evaluate("""()=>{
                        const ask=document.createElement("button");
                        ask.textContent="Ask user";
                        ask.onclick=()=>{if(field.value.trim()){act("ask "+field.value);field.value=""}};
                        document.querySelector("#send").after(ask);
                        const answer=document.createElement("div");
                        answer.id="answer";
                        answer.textContent="To clarify the task, type a question below and select Ask user.";
                        answer.style="max-height:55px;overflow:auto";
                        document.querySelector("#goal").after(answer);
                        img.style.width="min(100%, calc((100vh - 227px)*16/9))";
                    }""")
                if sky:
                    if launch("check") != "ready":
                        raise RuntimeError("Composer unavailable")
                    await page.bring_to_front()
                from livestage.skydive_review import Review

                review = Review()
                capture = (
                    feed.capture(
                        page,
                        work / f"desktop-{len(phases)}.mp4",
                        a.live if a.record_video else None,
                        recordings,
                    )
                    if a.live
                    else contextlib.nullcontext()
                )
                try:
                    async with capture:
                        start = time.monotonic()
                        limit = panel_budget(a.seconds, total, steps, offset)[0]
                        deadline = start + limit
                        if sky:
                            if launch("remote") != "submitted":
                                raise RuntimeError("Not submitted")
                            try:
                                await review.start(page, launch)
                                end = SessionEnd()
                                stopped = False
                                observed = None
                                for tick in range(int(limit) + 1):
                                    if failure:
                                        raise failure[0]
                                    if await page.evaluate("window.done"):
                                        break
                                    if (
                                        not panel_budget(a.seconds, total, steps, offset)[1]
                                        or time.monotonic() > deadline
                                    ):
                                        break
                                    if tick % 5 == 0:
                                        try:
                                            state = await asyncio.to_thread(launch, "state")
                                        except subprocess.SubprocessError:
                                            state = "unknown"
                                        if state != observed:
                                            if state not in ("active", "idle", "unknown"):
                                                raise RuntimeError("Invalid composer state")
                                            with (work / "composer.jsonl").open("a") as f:
                                                print(
                                                    json.dumps(
                                                        [
                                                            len(phases),
                                                            round(time.monotonic() - start, 3),
                                                            state,
                                                            len(steps) - offset,
                                                        ]
                                                    ),
                                                    file=f,
                                                )
                                            print(uid, "composer", state, flush=True)
                                            observed = state
                                        now = time.monotonic()
                                        last = (
                                            start + steps[-1][0] - total
                                            if len(steps) > offset
                                            else None
                                        )
                                        if end.observe(state, now, last):
                                            stopped = True
                                            break
                                    await asyncio.sleep(1)
                                if await page.evaluate("window.done"):
                                    status = "finish"
                                elif stopped:
                                    status = "stopped"
                                elif not panel_budget(a.seconds, total, steps, offset)[1]:
                                    status = "step_limit"
                                else:
                                    status = "timeout"
                            except asyncio.CancelledError:
                                raise
                            except Exception as e:
                                from playwright.async_api import TimeoutError as PWTimeout

                                if not isinstance(e, PWTimeout):
                                    raise
                                status = "timeout"
                        else:

                            async def confirm(command, verdict):
                                accepted = not getattr(
                                    verdict, "force", False
                                ) and await confirm_guest(page, verdict.action)
                                approvals.append([len(steps), command.verb, accepted])
                                return accepted

                            async def relay(result, keys):
                                nonlocal modifiers
                                modifiers = guest_modifiers(keys)
                                before = len(steps)
                                handled = await relay_input(
                                    page, result, first["keyboard"], modifiers
                                )
                                if (
                                    handled
                                    and result.command.verb in ("type", "press", "scroll")
                                    and not result.error
                                    and len(steps) == before
                                ):
                                    result.error = "Guest input budget exhausted"
                                    result.injected = False
                                entry = [
                                    before,
                                    result.command.verb,
                                    bool(result.error),
                                    len(steps),
                                ]
                                if result.error and result.command.verb == "press":
                                    keys = result.command.args["keys"]
                                    entry.append(keys if len(keys) > 1 else ["single"])
                                with (work / "executor.jsonl").open("a") as log:
                                    print(json.dumps(entry), file=log)
                                return handled

                            observer = (
                                freefall_display(observations)
                                if a.live
                                else contextlib.nullcontext()
                            )
                            async with observer as observe:
                                status = await run_freefall(
                                    remote.free,
                                    page,
                                    "The remote desktop is Ubuntu. Use only its visible GUI through this page. "
                                    + first["instruction"]
                                    + (
                                        " Use the text field and Ask user for clarification."
                                        if first.get("interactive")
                                        else ""
                                    ),
                                    confirm=confirm,
                                    observe=observe,
                                    relay=relay,
                                    telemetry=decisions,
                                )
                        elapsed = time.monotonic() - start
                        await asyncio.wait_for(
                            page.evaluate("()=>{window.done=true;return window.queue}"), 45
                        )
                        if failure:
                            raise failure[0]
                        if page.url != "about:blank" or page.context.pages != [page]:
                            raise RuntimeError("Left page")
                finally:
                    try:
                        await review.finish()
                    finally:
                        if sky:
                            stop_phase(work, launch)
                    await browser.close()
            return status, elapsed

        while True:
            started = time.time()
            if shared:
                left, inputs = panel_budget(a.seconds, total, steps, len(steps))
                if not left or not inputs:
                    status = "timeout" if not left else "step_limit"
                    score = await rpc("grade")
                    if "score" in score:
                        break
                    first = score
                    continue
            offset = len(steps)
            status, elapsed = await run_phase(first)
            (work / "steps.json").write_text(json.dumps(steps))
            if sky:
                check_connection(status, steps[offset:], started, time.time())
            if sky:
                prepare.set()
                # Browser closed and launcher stopped. The guest retains its site
                # locks through grading. Earlier phases can still need the desktop.
                if first.get("final_phase") is True:
                    released.set()
            print(uid, "grading", flush=True)
            score = await rpc("grade")
            total += elapsed
            phases.append(dict(status=status, seconds=round(elapsed, 3)))
            if "score" in score:
                break
            first = score
        if len(phases) > 1:
            (work / "phases.json").write_text(json.dumps(phases))
        if a.official or isinstance(score["score"], dict):
            (work / "evaluation.json").write_text(json.dumps(score["score"], allow_nan=False))
        score["score"] = numeric_score(score["score"])
        result = dict(
            trial,
            **score,
            status=status,
            seconds=round(total, 3),
            model=version,
            release=plan["release"],
            trace=work.name,
        )
        if shared:
            result.update(rules)
        if a.live:
            result["recordings"] = recordings
            if not sky:
                result["observations"] = observations
        if not sky:
            result["max_tokens"] = a.tokens if a.official else 16384
            if a.official:
                result["decision_policy"] = "brain-deadline"
                result["interface"] = DIRECT_INTERFACE
                if pilot or a.seconds == 3600:
                    result.update(task_seconds=a.seconds, task_turns=500)
                else:
                    result["phase_seconds"] = a.seconds
                result["execution_host"] = "local" if a.host == "local" else "ssh"
                result["planner_policy"] = PLANNER_POLICY
                result["blank_turns"] = decisions.blanks
                result["freefall_revision"] = a.official
                result["platform"] = "linux"
                result["display_mode"] = "live" if a.live else "action_snapshots"
                result["observations"] = observations
            result["decider"] = "openai:gpt-6-luna"
            result["keyboard"] = "guest-v1"
            result["decisions"] = dict(decisions.counts)
            if a.confirm_guest:
                result["guest_confirmations"] = sum(ok for _, _, ok in approvals)
                (work / "confirmations.json").write_text(json.dumps(approvals))
        delivered = sum(cmd != "screen" and not cmd.startswith("ask ") for _, cmd, _ in steps)
        if score["actions"] != delivered:
            raise RuntimeError("Guest action count differs from acknowledged inputs")
        if pilot:
            import httpx

            from livestage.lex_pilot import evidence

            audit = httpx.get(
                os.environ["OPENAI_BASE_URL"] + "/audit",
                timeout=40,
                headers={"Authorization": "Bearer " + os.environ["OPENAI_API_KEY"]},
            )
            audit.raise_for_status()
            requests = audit.json()
            failures = [
                k
                for k in decisions.counts
                if k
                not in {
                    "step_done",
                    "needs_replan",
                    "replan_requested",
                    "retries",
                    "CancelledError",
                }
            ]
            result.update(
                product="lex-freefall",
                model=pilot["planner"]["model"],
                decider=pilot["routes"]["decider"]["model"],
                protocol=pilot,
                requests=requests,
                decision_failures=failures,
                decision_policy="strict-luna-30s",
                turns=sum(x["turns"] for x in observations),
                evidence=evidence(work),
            )
            if (
                failures
                or not requests
                or any(
                    r["status"] != 200
                    or (
                        r.get("resolved")
                        and r["resolved"]
                        not in {r["model"], r["model"].removeprefix("lex-openai/")}
                    )
                    for r in requests
                )
            ):
                (work / "invalid.json").write_text(json.dumps(result))
                raise RuntimeError(f"Incomplete provider protocol: {failures}")
            print(uid, status, score["score"], result["turns"], delivered, flush=True)
        else:
            print(result, flush=True)
        (work / "result.json").write_text(json.dumps(result, allow_nan=False))
        if previous is None:
            os.link(work / "result.json", index)
        else:
            if index.read_bytes() != previous:
                raise RuntimeError("Trial changed while rerunning")
            # Keep both traces. Publish the first completed retry regardless of score.
            os.link(work / "result.json", work / "promote")
            os.replace(work / "promote", index)
    finally:
        try:
            await close_guest(
                proc, graded=(work / "result.json").is_file() or (work / "invalid.json").is_file()
            )
        finally:
            receiver.cancel()
            await asyncio.gather(receiver, return_exceptions=True)


async def close_guest(proc, *, graded):
    # EOF cancels blocked setup. After a score, let the guest finish cleanup
    # before closing stdin so its disconnect watcher doesn't interrupt teardown.
    if not graded:
        proc.stdin.close()
    try:
        await asyncio.wait_for(proc.wait(), 15)
    except TimeoutError:
        proc.terminate()
    finally:
        if graded:
            proc.stdin.close()


if __name__ == "__main__":
    os.umask(0o077)
    endpoint = os.getenv("OPENAI_BASE_URL", "")
    if endpoint and not re.fullmatch(
        r"http://127[.]0[.]0[.]1:[0-9]{1,5}/v1|https://api[.]openai[.]com/v1", endpoint
    ):
        raise ValueError("Use the official endpoint or a local credential relay")
    for name in tuple(os.environ):
        if name not in {
            "OPENAI_API_KEY",
            "DEEPSEEK_API_KEY",
            "OPENAI_BASE_URL",
            "LIVESTAGE_FOREGROUND",
            "HOME",
        }:
            del os.environ[name]
    os.environ["PATH"] = os.defpath
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--live", type=Path, help="Absolute path to FFmpeg for continuous desktop capture"
    )
    parser.add_argument("--record-video", action="store_true")
    parser.add_argument("host")
    parser.add_argument("plan", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("ids", nargs="+")
    parser.add_argument("product", choices=("skydive", "freefall"))
    parser.add_argument("--launcher", type=Path)
    parser.add_argument("--seconds", type=int, choices=(600, 1800, 3600), default=600)
    parser.add_argument("--checkout", type=Path, required=True)
    parser.add_argument("--judge-python", type=Path, required=True)
    parser.add_argument("--confirm-guest", action="store_true")
    parser.add_argument("--official", action="store_true")
    parser.add_argument("--tokens", type=int, choices=[600, 16384])
    args = parser.parse_args()
    if args.record_video and (not args.live or "050" in args.ids):
        parser.error("Video requires a recording-eligible live task")
    if not args.official and (
        not args.launcher
        or args.seconds not in ((600, 1800) if args.product == "skydive" else (600,))
    ):
        parser.error("Unsupported panel budget or missing launcher")
    if args.tokens and not args.official:
        parser.error("--tokens requires --official")
    if args.official and not args.tokens:
        args.tokens = 600
    if args.official:
        from livestage.freefall_profile import desktop_revision, settings

        if args.product != "freefall" or ("050" in args.ids if args.live else args.ids != ["050"]):
            parser.error("Use --live except for task 050, run alone without recording")
        settings(desktop=True)
        args.confirm_guest = True
        args.official = desktop_revision()
    if args.product == "freefall":
        for uid in args.ids:
            if not re.fullmatch("[0-9]{3}", uid):
                parser.error("Invalid task ID")
            file = args.output / args.product / uid / "result.json"
            if not file.exists():
                continue
            saved = json.loads(file.read_bytes())
            if args.official and (
                saved.get("interface") != DIRECT_INTERFACE
                or saved.get("task_seconds", saved.get("phase_seconds")) != args.seconds
                or (args.seconds == 3600 and saved.get("task_turns") != 500)
                or saved.get("execution_host") != ("local" if args.host == "local" else "ssh")
            ):
                parser.error("Use a new output for direct guest execution or a changed budget")
            if (
                args.official
                and saved.get("decision_policy") != "brain-deadline"
                and saved.get("decisions", {}).get("TimeoutError")
            ):
                parser.error(
                    "Earlier decision deadline triggered. Preserve the run and use a new output."
                )
            if args.official and not compatible_planner(saved):
                parser.error("Use a new directory for blank-turn recovery")
            if saved.get("freefall_revision", False) != args.official or (
                args.official
                and (saved.get("max_tokens") != args.tokens or saved.get("platform") != "linux")
            ):
                parser.error("Use a separate output for each Freefall version")
    plan = json.loads(args.plan.read_bytes())
    with device_lock() if args.product == "skydive" else contextlib.nullcontext():
        jobs = pending(plan, args.output, args.product, args.ids, confirm_guest=args.confirm_guest)
        failed = asyncio.run(pipeline(jobs, lambda *job: run(args, *job)))
        if failed:
            raise SystemExit(f"Interrupted trials: {failed}")
