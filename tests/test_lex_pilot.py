import base64
import io
import json
import os
import runpy
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from livestage.lex_pilot import cached, evidence, fingerprint, protocol

ROOT = Path(__file__).resolve().parents[1]
CLI = runpy.run_path(str(ROOT / "scripts/lex-pilot.py"))
GUEST = runpy.run_path(str(ROOT / "scripts/osworld-guest.py"))


class PilotTests(unittest.TestCase):
    def test_full_desktop_budget_and_inventory(self):
        from livestage.osworld_direct import remaining_budget

        benchmarks = json.loads((ROOT / "docs/next-run.json").read_bytes())["benchmarks"]
        configs = [protocol(ROOT, "A", f"{i:03}", official_openai=True) for i in range(1, 109)]
        self.assertEqual({c["budget"]["seconds_per_task"] for c in configs}, {1800})
        self.assertEqual(benchmarks["macarena"]["seconds_per_task"], 1800)
        self.assertEqual(sum(c["network"] == "online" for c in configs), 26)
        self.assertEqual([c["task"] for c in configs if not c["live"]], ["050"])
        for invalid in ("000", "109", "1", "00/"):
            with self.assertRaises(ValueError):
                protocol(ROOT, "A", invalid, official_openai=True)
        for elapsed, left in [(1700, 100), (1801, 0)]:
            self.assertEqual(
                remaining_budget(1800, elapsed, [{"turns": 160}], pilot=True), (left, 340)
            )
        self.assertEqual(remaining_budget(1800, 1700, []), (1800, 200))

    def test_bounded_inventory_and_roles(self):
        data = json.loads((ROOT / "docs/next-run.json").read_bytes())
        self.assertEqual(set(data["methods"]), {"lex-freefall", "glide", "skydive"})
        sample = data["benchmarks"]["osworld-v21"]
        self.assertEqual(len(set(sample["selection"])), 12)
        self.assertTrue({"013", "038", "044"} <= set(sample["selection"]))
        self.assertEqual(len(set(sample["online"]) & set(sample["selection"])), 3)
        with self.assertRaises(ValueError):
            protocol(ROOT, "B", "050")
        for candidate in ("B", "A"):
            config = protocol(ROOT, candidate, "013")
            for role, effort in [("judge", "low"), ("simulator", "high")]:
                body = {"messages": [], "max_tokens": 4096}
                self.assertEqual(
                    CLI["route"]("/v1/" + role, body, config), ("deepseek", "chat/completions")
                )
                self.assertEqual(
                    (body["model"], body["thinking"]["type"], body["reasoning_effort"]),
                    ("deepseek-flash", "enabled", effort),
                )
            body = {"model": "gpt-6-luna"}
            self.assertEqual(CLI["route"]("/v1/decisions", body, config), ("token_va", "decisions"))
            self.assertEqual(body["model"], "lex-openai/gpt-6-luna")
        with self.assertRaises(ValueError):
            CLI["route"](
                "/v1/chat/completions",
                dict(
                    model="deepseek-flash",
                    thinking={"type": "disabled"},
                    max_tokens=4096,
                    stream=True,
                ),
                protocol(ROOT, "B", "013"),
            )

    def test_relay_recovers_before_connection_but_never_replays_read_errors(self):
        try:
            import httpx
        except ImportError:
            self.skipTest("Requires the pilot HTTP client")
        from contextlib import ExitStack

        for failure in (httpx.ConnectError("reset"), httpx.ReadError("lost stream")):
            attempts = []

            def transport(request, attempts=attempts, failure=failure):
                attempts.append(request.url)
                if len(attempts) == 1:
                    raise failure
                return httpx.Response(200, json={"ok": True})

            with (
                httpx.Client(transport=httpx.MockTransport(transport)) as client,
                ExitStack() as stack,
            ):
                record = {}

                def send(client=client, stack=stack, record=record):
                    return CLI["open_stream"](
                        stack, client, "https://example.invalid/v1/decisions", {}, "fixture", record
                    )

                if isinstance(failure, httpx.ReadError):
                    with self.assertRaises(httpx.ReadError):
                        send()
                    self.assertEqual(len(attempts), 1)
                else:
                    self.assertEqual(send().status_code, 200)
                    self.assertEqual(record["retries"], ["ConnectError"])
                    self.assertEqual(attempts, [attempts[0]] * 2)

    def test_direct_openai_is_distinct_and_never_changes_deepseek(self):
        direct = protocol(ROOT, "A", "013", official_openai=True)
        proxy = protocol(ROOT, "A", "013")
        self.assertNotEqual(fingerprint(direct), fingerprint(proxy))
        self.assertEqual(direct["planner"]["model"], "gpt-6.1-terra")
        for path, model in [("responses", "gpt-6.1-terra"), ("decisions", "gpt-6-luna")]:
            body = dict(model=model, stream=True, max_output_tokens=4096)
            self.assertEqual(CLI["route"]("/v1/" + path, body, direct), ("openai", path))
            self.assertEqual(body["model"], model)
        flash = protocol(ROOT, "B", "013", official_openai=True)
        self.assertEqual(flash["planner"], protocol(ROOT, "B", "013")["planner"])
        self.assertEqual(flash["routes"]["decider"], direct["routes"]["decider"])
        with patch.dict(
            os.environ,
            {
                "OPENAI_API_KEY": "official-fixture",
                "OPENAI_BASE_URL": "https://invalid.example",
                "TOKEN_VA_API_KEY": "proxy-fixture",
            },
            clear=True,
        ):
            self.assertEqual(
                CLI["connection"]("openai"), ("https://api.openai.com/v1", "official-fixture")
            )
            with self.assertRaises(ValueError):
                CLI["connection"]("token_va")

    def test_isolated_cli_reports_the_current_snapshot_without_credentials(self):
        import subprocess
        import sys

        with tempfile.TemporaryDirectory() as tmp:
            output = subprocess.check_output(
                [
                    sys.executable,
                    "-I",
                    str(ROOT / "scripts/lex-pilot.py"),
                    "A",
                    "013",
                    "--official-openai",
                    "--check",
                ],
                cwd=tmp,
                env={"PATH": os.defpath},
            )
        self.assertEqual(json.loads(output), protocol(ROOT, "A", "013", official_openai=True))

    def test_selection_requires_the_original_grade(self):
        import hashlib

        read = runpy.run_path(str(ROOT / "scripts/lex-selection.py"))["read_trial"]
        config = dict(protocol(ROOT, "B", "013"), task_sha256="abc")
        location = f"results/{fingerprint(config)}/freefall/013/result.json"
        for grade in (b"0", b'{"score":0,"phases":[0,0]}'):
            result = dict(
                protocol=config,
                product="lex-freefall",
                id="013",
                sha256="abc",
                trace="tmpabc",
                decision_failures=[],
                score=0,
                recordings=[dict(file="end.jpg", sha256="image")],
                task_seconds=1800,
                task_turns=500,
                actions=1,
                observations=[dict(kept=1, grabs=1, turns=1)],
                turns=1,
                seconds=1,
                status="done",
                decisions={},
                requests=[],
                evidence={"evaluation.json": hashlib.sha256(grade).hexdigest(), "end.jpg": "image"},
            )

            def load(row, data):
                with patch("subprocess.check_output", side_effect=[json.dumps(row).encode(), data]):
                    return read("host", location, "B", "013")

            self.assertEqual(load(result, grade)["score"], 0)
            for altered, data in [
                (dict(result, score=1), grade),
                (dict(result, score=1), b"1"),
                (dict(result, score=False), grade),
            ]:
                with self.assertRaises(ValueError):
                    load(altered, data)

    def test_restart_keeps_zero_and_rejects_modified_evidence(self):
        config = protocol(ROOT, "B", "013")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            index = root / "result.json"
            trace = root / "attempt"
            trace.mkdir()
            (trace / "desktop-0.jpg").write_bytes(b"capture")
            (trace / "evaluation.json").write_bytes(b'{"score":0,"phases":[0,0]}')
            self.assertFalse(cached(index, config))
            result = dict(
                trace=trace.name,
                protocol=config,
                score=0,
                requests=[{"status": 200}],
                decision_failures=[],
                recordings=[{"kind": "final-frame"}],
                evidence=evidence(trace),
            )
            (trace / "result.json").write_text(json.dumps(result))
            os.link(trace / "result.json", index)
            with patch.dict(os.environ, {}, clear=True):
                self.assertTrue(cached(index, config))
                index.write_text(json.dumps(dict(result, score=1)))
                with self.assertRaises(ValueError):
                    cached(index, config)
                index.write_text(json.dumps(result))
            for field in (
                "task",
                "upstream",
                "sources",
                "routes",
                "planner",
                "budget",
                "desktop",
                "network",
                "grading",
            ):
                other = deepcopy(config)
                other[field] = None
                self.assertNotEqual(fingerprint(config), fingerprint(other))
                with self.assertRaises(ValueError):
                    cached(index, other)
            (trace / "desktop-0.jpg").write_bytes(b"broken")
            with self.assertRaises(ValueError):
                cached(index, config)

    def test_shared_panel_uses_the_same_judge_and_simulator(self):
        import sys

        from livestage.lex_pilot import backend

        routes = protocol(ROOT, "A", "007", official_openai=True)["routes"]
        client = Mock()
        client.post.return_value.json.return_value = dict(
            choices=[dict(finish_reason="stop", message=dict(content="OK"))],
            usage=dict(completion_tokens=11, completion_tokens_details=dict(reasoning_tokens=10)),
        )
        with (
            patch.dict(sys.modules, httpx=client),
            patch.dict(os.environ, DEEPSEEK_API_KEY="fixture", clear=True),
        ):
            for role, effort in (("judge", "low"), ("simulator", "high")):
                self.assertEqual(
                    backend(dict(kind="chat", messages=[], role=role), routes=routes), "OK"
                )
                self.assertEqual(
                    client.post.call_args.args[0], "https://api.deepseek.com/chat/completions"
                )
                self.assertEqual(client.post.call_args.kwargs["json"]["reasoning_effort"], effort)

    def test_short_model_answers_keep_their_visible_budget(self):
        import sys

        from livestage.lex_pilot import backend

        for role in ("judge", "simulator"):
            request = dict(
                role=role, kind="text", prompt="Return OK", images=[], default_max_tokens=16
            )
            reply = dict(
                choices=[dict(finish_reason="stop", message=dict(content="OK"))],
                usage=dict(
                    completion_tokens=101, completion_tokens_details=dict(reasoning_tokens=100)
                ),
            )
            client = Mock()
            client.post.return_value.json.return_value = reply
            with (
                patch.dict(sys.modules, httpx=client),
                patch.dict(
                    os.environ, OPENAI_BASE_URL="http://localhost", OPENAI_API_KEY="temporary"
                ),
            ):
                self.assertEqual(backend(request), "OK")
                self.assertGreaterEqual(client.post.call_args.kwargs["json"]["max_tokens"], 101)
                reply["usage"]["completion_tokens"] = 117
                with self.assertRaises(ValueError):
                    backend(request)
                reply["choices"][0]["message"]["content"] = ""
                with self.assertRaises(ValueError):
                    backend(request)

    def test_network_restricted_to_guest(self):
        for mode in ("offline", "online"):
            code = GUEST["network_policy"](mode, "172.18.0.1", 40213, 45321, 45322)
            compile(code, "guest", "exec")
            for port in (45321, 45322):
                self.assertIn(f"172.18.0.1 --dport {port} -j ACCEPT", code)
            self.assertNotIn("ESTABLISHED,RELATED", code)
            self.assertIn("--ctdir REPLY", code)
            self.assertIn("iptables -I FORWARD 1 -j LEX_FORWARD", code)
            self.assertIn("LEX_FORWARD -j LEX_EGRESS", code)
            self.assertIn("ip6tables -I FORWARD 1 -j REJECT", code)
            self.assertNotIn("udp --dport 53", code)
            self.assertNotIn("tcp --dport 53", code)
            self.assertIn("172.18.0.1 --dport 40213", code)
            self.assertIn("LEX_EGRESS -j REJECT", code)
            self.assertEqual("--dports 80,443" in code, mode == "online")
            if mode == "online":
                self.assertLess(code.index("192.168.0.0/16"), code.index("--dports 80,443"))


class PilotWorkerTests(unittest.IsolatedAsyncioTestCase):
    def test_guest_lock_only_excludes_the_same_desktop(self):
        try:
            from freefall.safety.acting import AgentActing, acting
        except ImportError:
            self.skipTest("Requires Freefall 0.4.0")
        from livestage.lex_pilot import guest_home

        original = Path.home()
        with tempfile.TemporaryDirectory() as tmp:
            with guest_home(Path(tmp) / "vm1"), acting():
                with guest_home(Path(tmp) / "vm2"), acting():
                    self.assertNotEqual(Path.home(), original)
                with self.assertRaises(AgentActing), acting():
                    pass
        self.assertEqual(Path.home(), original)

    async def test_unknown_return_after_a_prior_send_still_allows_inspection(self):
        try:
            from freefall.brain import Brain
        except ImportError:
            self.skipTest("Requires Freefall 0.4.0")
        from dataclasses import replace

        original = Brain._resend_verdict

        def with_previous_send(brain, cmd, v, sends):
            if v.reason == "the focused element is unknown":
                return replace(v, reason=v.reason + "; sends again: " + warning)
            return original(brain, cmd, v, sends)

        with patch.object(Brain, "_resend_verdict", with_previous_send):
            for warning, recover in [
                ("a message was already sent in turn 1 of this task", True),
                ("the same message to the same place was already sent in turn 1", False),
            ]:
                with self.subTest(warning=warning):
                    await self.exercise_return(previous_send=True, recover=recover)

    async def test_return_requires_fresh_guest_focus(self):
        await self.exercise_return()

    async def exercise_return(self, previous_send=False, recover=True):
        try:
            from freefall import __version__
        except ImportError:
            self.skipTest("Requires Freefall 0.4.0")
        if __version__ != "0.4.0":
            self.skipTest("Requires Freefall 0.4.0")
        from freefall.decide.base import Answer
        from freefall.providers.openai_responses import OpenAIResponses, StreamTiming
        from PIL import Image

        from livestage.osworld_direct import drive

        buf = io.BytesIO()
        Image.new("RGB", (1920, 1080), "white").save(buf, "JPEG")
        frame = base64.b64encode(buf.getvalue()).decode()
        field = dict(
            app="Google Chrome", element=dict(role="AXTextField", title="Search"), stamp="X"
        )

        async def decide(self, questions, **kw):
            return [
                Answer(
                    q.name,
                    q.kind,
                    probability=float(
                        q.name == "step_done" and active and active[-1] == "finished"
                    ),
                    score=0,
                )
                for q in questions
            ]

        calc = dict(app="soffice", element=dict(role="AXTextField", title="Name Box"), stamp="X")
        for fields, changed, expected in [
            ([None], False, 0),
            ([field], True, 0),
            ([field], False, 1),
            ([calc, calc], False, 2),
            ([None, field, None, field, None, field], False, 3),
            ([None, None, None, field], False, 0),
            ([None, "navigate", None, "navigate", None, field], False, 1),
        ]:
            if previous_send and fields != [None]:
                continue
            sent = []
            feed = SimpleNamespace(latest=frame)
            states = iter(fields)
            active = []

            async def stream(
                self, messages, *, images, states=states, active=active, fields=fields, **kw
            ):
                self.timing = StreamTiming()
                self.timing.output_tokens = 1
                if not images:
                    yield "Check the requested field."
                    return
                active.append(next(states, "finished"))
                if len(fields) > 2 and active[-1] != "finished":
                    yield f"click {100 * len(active)} 200\n"
                if active[-1] == "navigate":
                    return
                if active[-1] == "finished":
                    yield 'done "Finished"\n'
                else:
                    yield "press return\n"

            async def rpc(action, active=active, sent=sent, changed=changed, feed=feed):
                if action == "focus":
                    return dict(focus=active[-1])
                if not changed:
                    buf = io.BytesIO()
                    Image.new("RGB", (1920, 1080), ("red", "green", "blue")[len(active) % 3]).save(
                        buf, "JPEG"
                    )
                    feed.latest = base64.b64encode(buf.getvalue()).decode()
                if isinstance(action, str) and action.startswith("click "):
                    return dict(frame=feed.latest)
                sent.append(action)
                return dict(changed=True) if changed else dict(frame=feed.latest)

            with (
                self.subTest(fields=fields, changed=changed),
                tempfile.TemporaryDirectory() as tmp,
                patch.dict(os.environ, {"OPENAI_API_KEY": "fixture", "HOME": tmp}),
                patch.object(OpenAIResponses, "stream", stream),
                patch("freefall.decide.openai_decisions.OpenAIDecisions.decide", decide),
            ):
                steps = []
                await drive(
                    dict(
                        frame=frame,
                        instruction="Select two cells in Calc."
                        if fields[0] is calc
                        else "Run the search in the search field.",
                        interactive=fields[0] is calc,
                        keyboard=["enter"],
                    ),
                    feed,
                    rpc,
                    Path(tmp),
                    steps,
                    0,
                    0,
                    [],
                    [],
                    Mock(),
                    4096,
                    "fixture",
                    True,
                    3600,
                    pilot=protocol(ROOT, "A", "013"),
                )
                if previous_send and fields == [None]:
                    self.assertEqual("finished" in active, recover)
                self.assertEqual(sent, [dict(key="enter", stamp="X")] * (expected + int(changed)))
                self.assertEqual(sum(step[1] == "enter" for step in steps), expected)

    async def test_queue_zoom_notes_empty_turn_and_acknowledged_click(self):
        replies = iter(
            [
                "",
                'note "cyan"\ntask add "check status"\ninspect 100 100 200 200\n',
                "click 500 500\n",
                'done "Complete"\n',
            ]
        )

        screenshots = await self.run_guest(lambda _: next(replies, 'done "Complete"\n'))
        self.assertTrue(
            any(
                "cyan" in text and "check status" in text and images > 1
                for text, images in screenshots
            )
        )
        self.assertIn("previous reply contained no text", screenshots[1][0])

    async def test_idle_inspections_replan_then_reset_after_receipt(self):
        def plan(history):
            if len(history) > 8 or any("No desktop input" in text for text, _ in history[:-1]):
                return 'done "Complete"\n'
            if "No desktop input" in history[-1][0]:
                return "click 500 500\n"
            return "inspect 100 100 200 200\n"

        history = await self.run_guest(plan)
        self.assertGreaterEqual(len(history), 5)
        self.assertNotIn("No desktop input", history[-1][0])

    async def test_planner_retains_early_findings_after_many_notes(self):
        facts = [f"finding-{i:02d}" for i in range(12)]
        replies = iter(
            [
                "".join(f'note "{fact}"\n' for fact in facts[:6]) + "inspect 100 100 200 200\n",
                "".join(f'note "{fact}"\n' for fact in facts[6:]) + "inspect 300 300 200 200\n",
                "click 500 500\n",
            ]
        )
        history = await self.run_guest(lambda _: next(replies, 'done "Complete"\n'))
        last = history[-1][0]
        for fact in facts:
            self.assertIn(fact, last)
        self.assertIn("499 inputs left", last)

    async def test_review_finds_an_unfinished_step_before_submitting(self):
        def plan(history):
            if len(history) == 1:
                return "click 500 500\n"
            if len(history) == 3:
                return "click 300 200\n"
            return 'done "Complete"\n'

        history = await self.run_guest(plan, expected=["click 960 540", "click 576 216"])
        self.assertIn("Verify both indicators", history[0][0])
        self.assertGreaterEqual(history[1][1], 2)
        self.assertIn("Review the saved result", history[2][0])
        self.assertEqual(sum("Review the saved result" in t for t, _ in history), 1)

    async def run_guest(self, plan, expected=None):
        try:
            from freefall import __version__
        except ImportError:
            self.skipTest("Requires the Freefall 0.4.0 worker")
        if __version__ != "0.4.0":
            self.skipTest("Requires Freefall 0.4.0")
        from freefall.decide.base import Answer
        from freefall.providers.deepseek import DeepSeekProvider
        from PIL import Image

        from livestage.osworld_direct import drive

        screenshots = []

        def frame(color):
            buf = io.BytesIO()
            Image.new("RGB", (1920, 1080), color).save(buf, "JPEG")
            return base64.b64encode(buf.getvalue()).decode()

        feed = SimpleNamespace(latest=frame("white"))
        sent = []

        async def rpc(action):
            sent.append(action)
            feed.latest = frame("green")
            return {"frame": feed.latest}

        async def stream(self, messages, *, images, **kw):
            if not images:
                self.timing.output_tokens = 1
                yield "Verify both indicators"
                return
            screenshots.append((messages[-1].content, len(images)))
            self.timing.output_tokens = 1
            output = plan(screenshots)
            if output:
                yield output

        async def decide(self, questions, **kw):
            return [
                Answer(q.name, q.kind, probability=float(q.name == "step_done"), score=0)
                for q in questions
            ]

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {"OPENAI_API_KEY": "fixture", "HOME": tmp}),
            patch.object(DeepSeekProvider, "stream", stream),
            patch("freefall.decide.openai_decisions.OpenAIDecisions.decide", decide),
        ):
            observations = []
            steps = []
            await drive(
                dict(frame=feed.latest, instruction="Check the status in the guest", keyboard=[]),
                feed,
                rpc,
                Path(tmp),
                steps,
                0,
                0,
                observations,
                [],
                Mock(),
                4096,
                "fixture",
                True,
                3600,
                pilot=protocol(ROOT, "B", "013"),
            )
            self.assertEqual(sent, expected or ["click 960 540"])
            self.assertEqual(len(steps), len(sent))
            if expected:
                log = [
                    json.loads(line)
                    for line in (Path(tmp) / "turns.jsonl").read_text().splitlines()
                ]
                self.assertEqual(log[0]["kind"], "requirements")
                self.assertEqual(len(log), len(screenshots) + 1)
                self.assertEqual(log[-1]["turn"], observations[0]["turns"])
            self.assertGreaterEqual(observations[0]["changes"], 1)
            return screenshots


class SelectionTests(unittest.TestCase):
    def test_only_retry_a_port_collision_before_the_worker_starts(self):
        import sys
        from unittest.mock import MagicMock

        selection = runpy.run_path(str(ROOT / "scripts/lex-selection.py"))

        def process(message):
            child = MagicMock()
            child.stdout = io.StringIO(message)
            child.returncode = 1
            return child

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(sys, "argv", ["pilot", "--host", "fixture", "--output", tmp]),
            patch(
                "subprocess.Popen",
                side_effect=[
                    process("Error: remote port forwarding failed for listen port 1234\n"),
                    process("Worker rejected task\n"),
                ],
            ) as launch,
        ):
            with self.assertRaises(SystemExit):
                selection["main"]()
            self.assertEqual(launch.call_count, 2)
            self.assertEqual(launch.call_args_list[0], launch.call_args_list[1])

    def test_cancelled_plans_are_attempts_but_completed_turns_must_fit_budget(self):
        import hashlib

        count = runpy.run_path(str(ROOT / "scripts/lex-selection.py"))["completed_turns"]
        records = b"".join(json.dumps({"turn": i}).encode() + b"\n" for i in range(5, 505))
        digest = hashlib.sha256(records).hexdigest()
        self.assertEqual(count(records, digest, 504), 500)
        with self.assertRaises(ValueError):
            count(records[:-1], digest, 504)
        with self.assertRaises(ValueError):
            count(records, digest, 499)
        extra = records + b'{"turn":505}\n'
        with self.assertRaises(ValueError):
            count(extra, hashlib.sha256(extra).hexdigest(), 505)

    def test_first_valid_group_only_no_per_task_selection(self):
        selection = runpy.run_path(str(ROOT / "scripts/lex-selection.py"))
        report = selection["report"]
        rows = [
            dict(
                candidate=name,
                task=uid,
                key=name + uid,
                score=score,
                seconds=1,
                turns=2,
                actions=3,
                tokens=4,
            )
            for uid in selection["POOL"]
            for name, score in [("B", 0 if uid == "013" else 1), ("A", 1 if uid == "013" else 0)]
        ]
        self.assertEqual(report(rows[:-1])["reuse"], [])
        result = report(rows)
        self.assertEqual(result["winner"], "B")
        self.assertEqual(result["remaining"], 96)
        self.assertIn("B013", result["reuse"])
        self.assertNotIn("A013", result["reuse"])
        with self.assertRaises(ValueError):
            report(rows + [rows[0]])
        for row in rows:
            row["score"] = (
                0.5 if row["candidate"] == "A" else int(selection["POOL"].index(row["task"]) < 6)
            )
        self.assertEqual(report(rows)["winner"], "B")
        for row in rows:
            row["score"] = 0
        self.assertIsNone(report(rows)["winner"])


class MacPilotWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_mac_guest_center_click_and_model_routes(self):
        try:
            from freefall import __version__
        except ImportError:
            self.skipTest("Requires the Freefall 0.4.0 worker")
        if __version__ != "0.4.0":
            self.skipTest("Requires the Freefall 0.4.0 worker")
        from contextlib import asynccontextmanager

        from freefall.decide.base import Answer
        from freefall.providers.base import StreamTiming
        from freefall.providers.openai_responses import OpenAIResponses
        from PIL import Image

        from livestage import macarena
        from livestage.lex_pilot import REVISION

        sent = []
        endpoint = "http://127.0.0.1:12345/v1"
        adapter = runpy.run_path(str(ROOT / "scripts/macarena/lex-adapter.py"))
        req = dict(
            product="lex-freefall",
            product_revision=REVISION,
            model=macarena.LEX_PLANNER,
            reasoning_effort=macarena.LEX_EFFORT,
            instruction="Click the center and finish",
            max_turns=60,
            timeout_s=1800,
            guest_ip="127.0.0.1",
        )

        @asynccontextmanager
        async def guest(req):
            async def call(cmd):
                if cmd == "screen":
                    buf = io.BytesIO()
                    Image.new("RGB", (1280, 800), "green" if sent else "white").save(buf, "JPEG")
                    return base64.b64encode(buf.getvalue()).decode()
                if cmd == "focus":
                    return "com.apple.finder AXDesktop"
                sent.append(cmd)
                return "ok"

            yield call

        observed = []

        async def stream(self, messages, **kwargs):
            observed.append((self.base_url, self.model, kwargs["max_tokens"]))
            self.timing = StreamTiming()
            self.timing.output_tokens = 1
            yield 'done "Complete"\n' if sent else "click 640 400\n"

        async def decide(self, questions, **kw):
            if self.base_url != endpoint:
                raise AssertionError("Wrong decision route")
            return [
                Answer(q.name, q.kind, probability=float(q.name == "step_done"), score=0)
                for q in questions
            ]

        run = adapter["run"]
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(run.__globals__, channel=guest),
            patch.dict(os.environ, OPENAI_BASE_URL=endpoint, OPENAI_API_KEY="fixture", HOME=tmp),
            patch.object(OpenAIResponses, "stream", stream),
            patch("freefall.decide.openai_decisions.OpenAIDecisions.decide", decide),
            patch("freefall.brain.loop.DECIDE_TIMEOUT_S", 30),
        ):
            with self.assertRaises(ValueError):
                await run(dict(req, guest_ip="192.0.2.10"))
            result = await run(req)
            self.assertEqual(sent, ["click 960 600"])
            self.assertEqual(result["actions"], 1)
            self.assertGreaterEqual(result["capture"]["changes"], 1)
            self.assertEqual(set(observed), {(endpoint, macarena.LEX_PLANNER, 4096)})

    async def test_guest_receipt_after_long_text_and_terminal_failures(self):
        from contextlib import asynccontextmanager

        try:
            import freefall
        except ImportError:
            self.skipTest("Requires Freefall")
        if freefall.__version__ != "0.4.0":
            self.skipTest("Requires Freefall 0.4.0")
        from livestage import macarena
        from livestage.lex_pilot import REVISION

        adapter = runpy.run_path(str(ROOT / "scripts/macarena/lex-adapter.py"))
        req = dict(
            product="lex-freefall",
            product_revision=REVISION,
            model=macarena.LEX_PLANNER,
            reasoning_effort=macarena.LEX_EFFORT,
            instruction="Type a paragraph",
            max_turns=60,
            timeout_s=1800,
            guest_ip="127.0.0.1",
        )

        @asynccontextmanager
        async def guest(req):
            async def call(cmd):
                return "ok"

            yield call

        for fault in ("decision", "exception"):

            async def drive(task, grab, send, focus, stats, fault=fault, **options):
                stats.update(turns=2, capture={"changes": 1})
                await send("click 20 20")
                if fault == "exception":
                    raise RuntimeError("private guest data")
                stats["decision_failures"] = [dict(reason="Unavailable", retry=False)]
                return "done"

            run = adapter["run"]
            with (
                patch.dict(run.__globals__, channel=guest),
                patch.dict(os.environ, OPENAI_BASE_URL="http://127.0.0.1:12345/v1"),
                patch("livestage.freefall_mac.drive", drive),
            ):
                result = await run(req)
            self.assertEqual(
                (result["status"], result["actions"], result["turns"]), ("failed", 1, 2)
            )
            self.assertEqual(result["receipts"][0][1:3], ["click", "ok"])
            self.assertEqual(result["capture"]["changes"], 1)
            self.assertTrue(result["error"])
            self.assertNotIn("private guest data", json.dumps(result))

    async def test_mac_helper_can_finish_maximum_editor_text(self):
        import asyncio
        from unittest.mock import AsyncMock

        adapter = runpy.run_path(str(ROOT / "scripts/macarena/lex-adapter.py"))
        proc = Mock()
        proc.stdin.drain = AsyncMock()
        proc.wait = AsyncMock()

        async def delayed():
            await asyncio.sleep(26)
            return b"ok\n"

        proc.stdout.readline = delayed
        req = dict(guest_ssh_port=1234, guest_ssh_key="fixture", timeout_s=1800)
        with (
            patch.dict(os.environ, TMPDIR="/tmp"),
            patch("asyncio.create_subprocess_exec", AsyncMock(return_value=proc)),
        ):
            async with adapter["channel"](req) as send:
                self.assertEqual(
                    await send("editor-text " + base64.b64encode(b"x" * 512).decode()), "ok"
                )
