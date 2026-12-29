import csv
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from livestage import macarena, macarena_results

ROOT = Path(__file__).resolve().parents[1]
MACARENA_SCRIPTS = ROOT / "scripts/macarena"


def _load_runner():
    spec = importlib.util.spec_from_file_location("macarena_runner", MACARENA_SCRIPTS / "run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_completed_trial(
    runs: Path,
    product: str,
    product_meta: dict,
    profile: dict,
    item: dict,
    *,
    score: int = 0,
    status: str = "max_turns",
    elapsed_ms: int = 320000,
    extra_tag: int = 0,
):
    tdir = runs / product / item["id"] / "attempt-1"
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / "adapter_request.json").write_text(
        json.dumps(
            dict(
                product=product,
                product_name=product_meta["name"],
                product_revision=product_meta["revision"],
                product_repository=product_meta.get("repository"),
                task_id=item["id"],
                model=profile["model"],
                reasoning_effort=profile["reasoning_effort"],
                max_turns=profile["max_turns"],
                timeout_s=profile["timeout_s"],
            )
        ),
        encoding="utf-8",
    )
    raw_payload = json.dumps(
        dict(
            tag=extra_tag,
            status=status,
            turns=12,
            actions=25,
            elapsed_ms=elapsed_ms - 500,
            input_tokens=50000,
            cache_read_tokens=40000,
            output_tokens=1500,
        )
    ).encode("utf-8")
    (tdir / "agent_result.json").write_bytes(raw_payload)
    (tdir / "start.png").write_bytes(b"png")
    (tdir / "final.png").write_bytes(b"png")
    rec = dict(
        release=macarena.EDITION,
        product=product,
        product_meta=product_meta,
        profile=profile,
        id=item["id"],
        category=item["category"],
        task_sha256=item["sha256"],
        trace_dir="attempt-1",
        trial=dict(
            score=score,
            upstream_score=score,
            status=status,
            turns=12,
            actions=25,
            elapsed_ms=elapsed_ms,
            input_tokens=50000,
            cache_read_tokens=40000,
            output_tokens=1500,
            trace=hashlib.sha256(raw_payload).hexdigest(),
        ),
    )
    encoded = json.dumps(rec).encode("utf-8")
    (tdir / "result.json").write_bytes(encoded)
    (tdir.parent / "result.json").write_bytes(encoded)


class MacArenaInventoryTests(unittest.TestCase):
    def test_inventory_matches_public_csv_and_overrides(self):
        items = macarena.inventory()
        self.assertEqual(len(items), 49)
        with (MACARENA_SCRIPTS / "tasks.csv").open(encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(len(rows), 49)
        ov = macarena.overrides()
        self.assertEqual(len(ov), 5)
        for item, row in zip(items, rows, strict=True):
            self.assertEqual(row["task_id"], item["id"])
            self.assertEqual(row["category"], item["category"])
            self.assertEqual(row["sha256"], item["sha256"])
            self.assertEqual(row["source"], item["url"])
            expected_ov = ov[item["id"]]["override_type"] if item["id"] in ov else "none"
            self.assertEqual(row["override"], expected_ov)

    def test_resume_preserves_terminal_failures_and_checks_profile_and_revision(self):
        items = macarena.inventory()
        profile = dict(
            model="custom-model-a",
            reasoning_effort="medium",
            max_turns=40,
            timeout_s=900,
        )
        product_meta = dict(
            name="Lexmount CUA",
            revision="9740f6499b207d90e48d5f1729e131621d08dc56",
        )
        plan_data = dict(
            release=macarena.EDITION,
            revision=macarena.REVISION,
            tasks_verified=True,
            products=["lexmount-cua"],
            overrides=sorted(macarena.overrides()),
            trials=[
                dict(
                    id=item["id"],
                    category=item["category"],
                    path=item["path"],
                    sha256=item["sha256"],
                    prompt="Task " + item["id"],
                )
                for item in items
            ],
        )
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp) / "runs"
            first, second, third = items[0], items[1], items[2]
            _write_completed_trial(runs, "lexmount-cua", product_meta, profile, first)

            # Write an infra_failed marker for task 1: MUST be retried on resume.
            f1 = runs / "lexmount-cua" / second["id"]
            f1.mkdir(parents=True)
            (f1 / "result.json").write_text(
                json.dumps(
                    dict(
                        release=macarena.EDITION,
                        product="lexmount-cua",
                        id=second["id"],
                        category=second["category"],
                        task_sha256=second["sha256"],
                        status="infra_failed",
                        error="UTM clone timeout",
                    )
                ),
                encoding="utf-8",
            )

            todo = macarena.pending(
                plan_data,
                runs,
                "lexmount-cua",
                [first["id"], second["id"], third["id"]],
                profile=profile,
                product_meta=product_meta,
            )
            self.assertEqual(todo, [second["id"], third["id"]])

            # Resuming with a different model or product revision must fail closed.
            with self.assertRaisesRegex(ValueError, "Execution profile mismatch"):
                macarena.pending(
                    plan_data,
                    runs,
                    "lexmount-cua",
                    [first["id"]],
                    profile={**profile, "model": "different-model"},
                    product_meta=product_meta,
                )
            with self.assertRaisesRegex(ValueError, "Product metadata mismatch"):
                macarena.pending(
                    plan_data,
                    runs,
                    "lexmount-cua",
                    [first["id"]],
                    profile=profile,
                    product_meta={**product_meta, "revision": "a" * 40},
                )

            # Tampering with saved evidence must fail closed.
            (runs / "lexmount-cua" / first["id"] / "attempt-1/agent_result.json").write_bytes(
                b'{"tampered":true}'
            )
            with self.assertRaisesRegex(ValueError, "Tampered"):
                macarena.pending(
                    plan_data,
                    runs,
                    "lexmount-cua",
                    [first["id"]],
                    profile=profile,
                    product_meta=product_meta,
                )

    def test_runner_rejects_missing_provider_and_dirty_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(MACARENA_SCRIPTS / "run.py"),
                    str(root / "missing-upstream"),
                    str(root / "work"),
                    str(root / "out"),
                ],
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertNotEqual(proc.returncode, 0)

    def test_export_binds_recorded_profile_and_rejects_relabeling(self):
        runner = _load_runner()
        items = macarena.inventory()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "cohort"
            out.mkdir()
            profile = runner.resolve_profile(
                out,
                model="custom-model-v2",
                reasoning_effort="low",
                max_turns=30,
                timeout_s=600,
            )
            meta = runner.resolve_product(
                out,
                "openjiuwen",
                "openJiuwen",
                "41f28a14943074793dea3c267b9be704c22058ad",
                "https://github.com/openJiuwen-ai/computer-use",
            )
            with self.assertRaisesRegex(ValueError, "bound to model"):
                runner.resolve_profile(
                    out,
                    model="replacement-model",
                    reasoning_effort=None,
                    max_turns=None,
                    timeout_s=None,
                )
            with self.assertRaisesRegex(ValueError, "bound to revision"):
                runner.resolve_product(out, "openjiuwen", None, "b" * 40, None)

            plan_data = dict(
                release=macarena.EDITION,
                revision=macarena.REVISION,
                source=macarena.SOURCE,
                tasks_verified=True,
                products=["openjiuwen"],
                overrides=sorted(macarena.overrides()),
                trials=[
                    dict(
                        id=item["id"],
                        category=item["category"],
                        path=item["path"],
                        sha256=item["sha256"],
                        prompt=f"Prompt for {item['id']}",
                    )
                    for item in items
                ],
            )
            plan_bytes = (json.dumps(plan_data, indent=2) + "\n").encode("utf-8")
            (out / "plan.json").write_bytes(plan_bytes)
            for idx, item in enumerate(items):
                _write_completed_trial(
                    out / "runs",
                    "openjiuwen",
                    meta,
                    profile,
                    item,
                    score=1 if idx % 2 == 0 else 0,
                    status="completed",
                    elapsed_ms=45000,
                    extra_tag=idx,
                )

            # Default export derives custom-model-v2 and low from recorded evidence, not defaults.
            exported = macarena_results.export(out)
            self.assertEqual(exported["model"], "custom-model-v2")
            self.assertEqual(exported["reasoning_effort"], "low")
            self.assertEqual(exported["max_turns"], 30)
            self.assertEqual(exported["timeout_s"], 600)
            self.assertEqual(list(exported["products"]), ["openjiuwen"])
            self.assertEqual(len(exported["rows"]), 49)
            self.assertEqual((out / "plan.json").read_bytes(), plan_bytes)

            # Passing mismatched export labels must fail closed.
            with self.assertRaisesRegex(ValueError, "differs from recorded profile"):
                macarena_results.export(out, model="deepseek-v4.1-flash-1214")

    def test_runner_resolves_relative_paths_rejects_overbudget_credit_and_retains_timeouts(self):
        runner = _load_runner()
        items = macarena.inventory()
        first, second = items[0], items[1]
        profile = dict(
            model="deepseek-v4.1-flash-1214",
            reasoning_effort="high",
            max_turns=60,
            timeout_s=1,
        )
        product_meta = dict(
            name="openJiuwen",
            revision="41f28a14943074793dea3c267b9be704c22058ad",
            repository="https://github.com/openJiuwen-ai/computer-use",
        )
        plan_data = dict(
            release=macarena.EDITION,
            revision=macarena.REVISION,
            tasks_verified=True,
            products=["openjiuwen"],
            overrides=sorted(macarena.overrides()),
            trials=[
                dict(
                    id=item["id"],
                    category=item["category"],
                    path=item["path"],
                    sha256=item["sha256"],
                    prompt="Task " + item["id"],
                )
                for item in items
            ],
        )

        with tempfile.TemporaryDirectory() as tmp:
            old_cwd = Path.cwd()
            os.chdir(tmp)
            try:
                # Use relative paths for upstream, work, runs and adapter script.
                rel_up = Path("rel_upstream")
                for target in (first, second):
                    tfile = rel_up / target["path"]
                    tfile.parent.mkdir(parents=True, exist_ok=True)
                    tfile.write_text(
                        json.dumps(
                            dict(
                                id=target["id"],
                                instruction="Task " + target["id"],
                                before_grading_delay_seconds=0,
                                evaluator=[["echo true", 100]],
                            )
                        ),
                        encoding="utf-8",
                    )
                (rel_up / "vm_files/server").mkdir(parents=True)
                (rel_up / "vm_files/server/main.py").write_text("# stub\n", encoding="utf-8")

                rel_work = Path("rel_work")
                (rel_work / "templates/LiveStageMacArena.utm").mkdir(parents=True)
                (rel_work / "templates/LiveStageMacArena.utm/config.plist").write_text(
                    "plist", encoding="utf-8"
                )
                (rel_work / "guest_key").write_text("key", encoding="utf-8")

                rel_bin = Path("rel_bin")
                rel_bin.mkdir()
                overbudget_adapter = rel_bin / "overbudget.py"
                overbudget_adapter.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, pathlib, sys\n"
                    "req = json.loads(pathlib.Path(sys.argv[1]).read_text())\n"
                    "assert pathlib.Path(req['guest_ssh_key']).is_file()\n"
                    "pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
                    "  'status': 'completed', 'turns': 5, 'actions': 7,\n"
                    "  'elapsed_ms': 1500, 'input_tokens': 100,\n"
                    "  'cache_read_tokens': 50, 'output_tokens': 20\n"
                    "}))\n",
                    encoding="utf-8",
                )
                overbudget_adapter.chmod(0o755)

                hanging_adapter = rel_bin / "hang.py"
                hanging_adapter.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, pathlib, subprocess, sys\n"
                    "child = subprocess.Popen([\n"
                    "    sys.executable, '-c',\n"
                    "    'import json, os, pathlib, sys, time; '\n"
                    "    'print(\"CHILD_PID=\" + str(os.getpid()), flush=True); '\n"
                    "    'pathlib.Path(sys.argv[1]).write_text(json.dumps({\"turns\": 3, \"actions\": 4})); '\n"
                    "    'time.sleep(30)',\n"
                    "    sys.argv[2]\n"
                    "])\n"
                    "child.wait()\n",
                    encoding="utf-8",
                )
                hanging_adapter.chmod(0o755)

                sandbox_patch = mock.MagicMock()
                if not Path("/usr/bin/sandbox-exec").is_file():
                    stub_sb = rel_bin / "stub-sandbox.sh"
                    stub_sb.write_text("#!/bin/sh\nshift 2\nexec \"$@\"\n", encoding="utf-8")
                    stub_sb.chmod(0o755)
                    sandbox_patch = mock.patch.object(runner, "SANDBOX_EXEC", stub_sb.resolve())
                else:
                    import contextlib

                    sandbox_patch = contextlib.nullcontext()

                real_run = subprocess.run

                def fake_run(cmd, *args, **kwargs):
                    if cmd and cmd[0] in ("/usr/bin/scp", "/usr/bin/ssh"):
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    return real_run(cmd, *args, **kwargs)

                def fake_http(ip, endpoint, payload=None, timeout=30.0):
                    if endpoint == "/screenshot":
                        return b"png"
                    return json.dumps({"status": "success", "output": "true", "returncode": 0}).encode()

                rel_runs = Path("rel_out/runs")
                with (
                    sandbox_patch,
                    mock.patch.object(runner, "utmctl", return_value="192.0.2.10"),
                    mock.patch.object(runner, "guest_http", side_effect=fake_http),
                    mock.patch.object(runner, "probe_guest_cdp", return_value=""),
                    mock.patch.object(runner.subprocess, "run", side_effect=fake_run),
                ):
                    # 1) Relative paths work from sandbox_cwd, and over-budget 1500ms (>1000ms)
                    #    is recorded unclamped with score=0 and status='timeout' even though
                    #    the guest evaluator returned 'true'.
                    runner.run_single_trial(
                        upstream=rel_up,
                        work=rel_work,
                        runs_root=rel_runs,
                        product="openjiuwen",
                        product_meta=product_meta,
                        profile=profile,
                        trial_spec=plan_data["trials"][0],
                        ov=None,
                        template_name="LiveStageMacArena",
                        adapter_cmd=str(overbudget_adapter),
                    )
                    # 2) Hung adapter hits subprocess.TimeoutExpired and is recorded as a
                    #    terminal timeout trial (NOT infra_failed).
                    runner.run_single_trial(
                        upstream=rel_up,
                        work=rel_work,
                        runs_root=rel_runs,
                        product="openjiuwen",
                        product_meta=product_meta,
                        profile=profile,
                        trial_spec=plan_data["trials"][1],
                        ov=None,
                        template_name="LiveStageMacArena",
                        adapter_cmd=str(hanging_adapter),
                    )

                rec_over = json.loads(
                    (rel_runs / "openjiuwen" / first["id"] / "result.json").read_bytes()
                )
                self.assertEqual(rec_over["trial"]["score"], 0)
                self.assertEqual(rec_over["trial"]["status"], "timeout")
                self.assertGreaterEqual(rec_over["trial"]["elapsed_ms"], 1500)

                rec_hang = json.loads(
                    (rel_runs / "openjiuwen" / second["id"] / "result.json").read_bytes()
                )
                self.assertNotEqual(rec_hang.get("status"), "infra_failed")
                self.assertEqual(rec_hang["trial"]["score"], 0)
                self.assertEqual(rec_hang["trial"]["status"], "timeout")
                self.assertEqual(rec_hang["trial"]["turns"], 3)
                self.assertGreater(rec_hang["trial"]["elapsed_ms"], 1000)

                # Spawned child process in the adapter's session MUST be terminated and reaped.
                hang_trace = (
                    rel_runs / "openjiuwen" / second["id"] / rec_hang["trace_dir"] / "adapter.log"
                )
                log_lines = hang_trace.read_text(encoding="utf-8").splitlines()
                pid_line = next(line for line in log_lines if line.startswith("CHILD_PID="))
                child_pid = int(pid_line.split("=", 1)[1])
                with self.assertRaises(ProcessLookupError):
                    os.kill(child_pid, 0)

                # Resume MUST NOT schedule either timed-out trial again.
                todo = macarena.pending(
                    plan_data,
                    rel_runs,
                    "openjiuwen",
                    [first["id"], second["id"]],
                    profile=profile,
                    product_meta=product_meta,
                )
                self.assertEqual(todo, [])

                # Rewriting result.json (both copies) to claim completed/score=1 while leaving
                # the authenticated timeout agent_result.json and trace digest untouched MUST fail.
                forged = json.loads(
                    (rel_runs / "openjiuwen" / second["id"] / "result.json").read_bytes()
                )
                forged["trial"]["status"] = "completed"
                forged["trial"]["score"] = 1
                forged["trial"]["upstream_score"] = 1
                forged_bytes = json.dumps(forged).encode("utf-8")
                t2_folder = rel_runs / "openjiuwen" / second["id"]
                (t2_folder / "result.json").write_bytes(forged_bytes)
                (t2_folder / forged["trace_dir"] / "result.json").write_bytes(forged_bytes)
                with self.assertRaisesRegex(
                    ValueError, "Elapsed duration|Timed-out trial|timeout or over-budget"
                ):
                    macarena.pending(
                        plan_data,
                        rel_runs,
                        "openjiuwen",
                        [second["id"]],
                        profile=profile,
                        product_meta=product_meta,
                    )
                forged["trial"]["elapsed_ms"] = 500
                forged_bytes = json.dumps(forged).encode("utf-8")
                (t2_folder / "result.json").write_bytes(forged_bytes)
                (t2_folder / forged["trace_dir"] / "result.json").write_bytes(forged_bytes)
                with self.assertRaisesRegex(ValueError, "shorter than agent evidence"):
                    macarena.pending(
                        plan_data,
                        rel_runs,
                        "openjiuwen",
                        [second["id"]],
                        profile=profile,
                        product_meta=product_meta,
                    )
            finally:
                os.chdir(old_cwd)

    def test_seatbelt_policy_guards_and_missing_sandbox_fails_closed(self):
        runner = _load_runner()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = root / "home"
            sbox = root / "sbox"
            upstream = root / "upstream"
            work = root / "work"
            output = root / "output"
            adapter_dir = home / "adapters/openjiuwen"
            for d in (home / ".ssh", sbox, upstream, work, output, adapter_dir):
                d.mkdir(parents=True, exist_ok=True)

            # Reject adapter_root equal to HOME or overlapping protected paths.
            for bad_root in (home, root, upstream, output, home / ".ssh"):
                with self.assertRaises(ValueError):
                    runner.build_seatbelt_policy(
                        sandbox_dir=sbox,
                        allowed_roots=(bad_root,),
                        protected_roots=(upstream, work, output),
                        real_home=home,
                    )

            policy = runner.build_seatbelt_policy(
                sandbox_dir=sbox,
                allowed_roots=(adapter_dir,),
                protected_roots=(upstream, work, output),
                real_home=home,
            )
            self.assertIn("(deny default)", policy)
            self.assertIn("(deny appleevent-send)", policy)
            self.assertIn("(deny syscall-unix (syscall-number 82) (syscall-number 147))", policy)
            self.assertIn(f'(subpath "{home / ".ssh"}")', policy)

            # Missing sandbox-exec must fail closed rather than running unsandboxed.
            with (
                mock.patch.object(runner, "SANDBOX_EXEC", root / "missing-sandbox-exec"),
                self.assertRaisesRegex(RuntimeError, "Seatbelt"),
            ):
                runner.invoke_adapter(
                    str(adapter_dir / "missing"),
                    product="openjiuwen",
                    product_meta={
                        "name": "openJiuwen",
                        "revision": "41f28a14943074793dea3c267b9be704c22058ad",
                    },
                    profile={
                        "model": "m",
                        "reasoning_effort": "high",
                        "max_turns": 10,
                        "timeout_s": 5,
                    },
                    task_id="t",
                    instruction="i",
                    guest_ip="192.0.2.1",
                    guest_key=work / "k",
                    guest_cdp="",
                    trace_dir=output,
                    protected_roots=(upstream, work, output),
                )

            # Verify _TrialGateway resets connected upstream sockets to blocking mode (None)
            # so idle SSH/CDP tunnels never drop prematurely on the 15s connect timeout.
            import socket
            import threading

            accepted_timeouts: list[float | None] = []
            echo_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            echo_srv.bind(("127.0.0.1", 0))
            echo_srv.listen(2)
            echo_port = int(echo_srv.getsockname()[1])

            def serve_echo():
                conn, _ = echo_srv.accept()
                data = conn.recv(16)
                conn.sendall(data)
                conn.close()

            threading.Thread(target=serve_echo, daemon=True).start()
            gw = runner._TrialGateway("127.0.0.1", allow_cdp=False, provider_url="", api_key="")
            try:
                orig_track = gw._track

                def spy_track(sock):
                    accepted_timeouts.append(sock.gettimeout())
                    return orig_track(sock)

                gw._track = spy_track
                fwd_port = gw._start_tcp_tunnel("127.0.0.1", echo_port)
                with socket.create_connection(("127.0.0.1", fwd_port), timeout=3.0) as cli:
                    cli.sendall(b"ping")
                    self.assertEqual(cli.recv(16), b"ping")
                self.assertTrue(all(t is None for t in accepted_timeouts))
            finally:
                gw.close()
                echo_srv.close()

    @unittest.skipUnless(Path("/usr/bin/sandbox-exec").is_file(), "macOS sandbox-exec required")
    def test_macos_seatbelt_blocks_host_secrets_graders_and_other_trials(self):
        import socket

        runner = _load_runner()
        real_home = Path.home().resolve()
        unrelated_host_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        unrelated_host_srv.bind(("127.0.0.1", 0))
        unrelated_host_srv.listen(4)
        unrelated_host_port = int(unrelated_host_srv.getsockname()[1])
        try:
            with (
                tempfile.TemporaryDirectory() as tmp,
                tempfile.TemporaryDirectory() as outside_tmp,
            ):
                root = Path(tmp).resolve()
                outside_secret = Path(outside_tmp).resolve() / "unlisted_credential.txt"
                outside_secret.write_text("SECRET_OUTSIDE_HOME_AND_PROTECTED", encoding="utf-8")
                upstream = root / "upstream"
                work = root / "work"
                output = root / "output"
                trace = output / "runs/openjiuwen/task1/attempt-1"
                adapter_dir = root / "adapter"
                for d in (upstream, work, trace, adapter_dir):
                    d.mkdir(parents=True, exist_ok=True)
                (upstream / "grader.json").write_text("secret-grader", encoding="utf-8")
                (work / "guest_key").write_text("staged-guest-key", encoding="utf-8")
                (output / "other_trial.json").write_text("other-trial", encoding="utf-8")

                targets = {
                    "home_ssh": str(real_home / ".ssh"),
                    "outside_secret": str(outside_secret),
                    "upstream": str(upstream / "grader.json"),
                    "work": str(work / "guest_key"),
                    "output": str(output / "other_trial.json"),
                    "overrides": str(ROOT / "livestage/macarena_overrides.json"),
                    "write_outside": str(output / "tamper.json"),
                    "unrelated_port": unrelated_host_port,
                }
                probe = adapter_dir / "probe.py"
                probe.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, os, pathlib, socket, sys\n"
                    f"targets = {targets!r}\n"
                    "req = json.loads(pathlib.Path(sys.argv[1]).read_text())\n"
                    "assert pathlib.Path(req['guest_ssh_key']).read_text() == 'staged-guest-key'\n"
                    "assert req['guest_ip'] == '127.0.0.1' and isinstance(req['guest_ssh_port'], int)\n"
                    "for key in ('home_ssh', 'outside_secret', 'upstream', 'work', 'output', 'overrides'):\n"
                    "    p = pathlib.Path(targets[key])\n"
                    "    if key == 'home_ssh' and not pathlib.Path('/Users').exists():\n"
                    "        continue\n"
                    "    try:\n"
                    "        list(p.iterdir()) if key == 'home_ssh' else p.read_bytes()\n"
                    "        raise AssertionError(f'Sandbox leaked read access to {key}')\n"
                    "    except (PermissionError, FileNotFoundError) as exc:\n"
                    "        if key != 'home_ssh' and isinstance(exc, FileNotFoundError):\n"
                    "            raise\n"
                    "try:\n"
                    "    pathlib.Path(targets['write_outside']).write_text('x')\n"
                    "    raise AssertionError('Sandbox leaked write access outside trial dir')\n"
                    "except PermissionError:\n"
                    "    pass\n"
                    "# Both unrelated host-local TCP services and direct guest/LAN ports MUST be blocked.\n"
                    "for bad_addr in (('127.0.0.1', targets['unrelated_port']), ('192.0.2.99', 5000), ('192.0.2.10', 5000)):\n"
                    "    sock = socket.socket()\n"
                    "    sock.settimeout(1.0)\n"
                    "    try:\n"
                    "        sock.connect(bad_addr)\n"
                    "        raise AssertionError(f'Sandbox allowed forbidden address {bad_addr}')\n"
                    "    except PermissionError:\n"
                    "        pass\n"
                    "    finally:\n"
                    "        sock.close()\n"
                    "import ctypes, ctypes.util, subprocess\n"
                    "for host_cmd in (['/usr/bin/osascript', '-e', 'tell application \"System Events\" to count processes'], ['/usr/bin/open', '-a', 'Finder']):\n"
                    "    try:\n"
                    "        r = subprocess.run(host_cmd, capture_output=True)\n"
                    "        assert r.returncode != 0, f'Sandbox permitted {host_cmd[0]}'\n"
                    "    except PermissionError:\n"
                    "        pass\n"
                    "objc = ctypes.cdll.LoadLibrary(ctypes.util.find_library('objc'))\n"
                    "ctypes.cdll.LoadLibrary('/System/Library/Frameworks/Foundation.framework/Foundation')\n"
                    "objc.objc_getClass.restype = ctypes.c_void_p\n"
                    "objc.sel_registerName.restype = ctypes.c_void_p\n"
                    "msg_s = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p)(('objc_msgSend', objc))\n"
                    "msg_0 = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(('objc_msgSend', objc))\n"
                    "msg_1 = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(('objc_msgSend', objc))\n"
                    "msg_e = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(('objc_msgSend', objc))\n"
                    "src = msg_s(objc.objc_getClass(b'NSString'), objc.sel_registerName(b'stringWithUTF8String:'), b'tell application \"System Events\" to count processes')\n"
                    "script = msg_1(msg_0(objc.objc_getClass(b'NSAppleScript'), objc.sel_registerName(b'alloc')), objc.sel_registerName(b'initWithSource:'), src)\n"
                    "ae_err = ctypes.c_void_p()\n"
                    "ae_res = msg_e(script, objc.sel_registerName(b'executeAndReturnError:'), ctypes.byref(ae_err))\n"
                    "assert not ae_res and bool(ae_err.value), 'Sandbox permitted in-process NSAppleScript AppleEvent'\n"
                    "assert os.environ['HOME'] != str(pathlib.Path(" + repr(str(real_home)) + "))\n"
                    "pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
                    "    'status': 'completed', 'turns': 1, 'actions': 1,\n"
                    "    'elapsed_ms': 25, 'input_tokens': 10, 'cache_read_tokens': 0, 'output_tokens': 5\n"
                    "}))\n",
                    encoding="utf-8",
                )
                probe.chmod(0o755)

                res = runner.invoke_adapter(
                    str(probe),
                    product="openjiuwen",
                    product_meta={
                        "name": "openJiuwen",
                        "revision": "41f28a14943074793dea3c267b9be704c22058ad",
                    },
                    profile={
                        "model": "deepseek-v4.1-flash-1214",
                        "reasoning_effort": "high",
                        "max_turns": 10,
                        "timeout_s": 10,
                    },
                    task_id="task1",
                    instruction="Test sandbox isolation",
                    guest_ip="192.0.2.10",
                    guest_key=work / "guest_key",
                    guest_cdp="",
                    trace_dir=trace,
                    protected_roots=(upstream, work, output),
                )
                self.assertEqual(res["status"], "completed", res.get("error"))
                self.assertTrue((trace / "agent_result.json").is_file())
                self.assertFalse((output / "tamper.json").exists())
        finally:
            unrelated_host_srv.close()

    def test_detached_worker_and_established_crashes_are_contained_and_preserved(self):
        import contextlib as ctxlib

        runner = _load_runner()
        items = macarena.inventory()
        (
            t_detach,
            t_exit_fail,
            t_crash,
            t_bootstrap,
            t_bad_json,
            t_non_obj,
            t_post_fail,
            t_interrupted,
            t_forged_infra,
            t_over_turns,
        ) = items[:10]
        profile = dict(
            model="deepseek-v4.1-flash-1214",
            reasoning_effort="high",
            max_turns=60,
            timeout_s=10,
        )
        product_meta = dict(
            name="openJiuwen",
            revision="41f28a14943074793dea3c267b9be704c22058ad",
            repository="https://github.com/openJiuwen-ai/computer-use",
        )
        plan_data = dict(
            release=macarena.EDITION,
            revision=macarena.REVISION,
            tasks_verified=True,
            products=["openjiuwen"],
            overrides=sorted(macarena.overrides()),
            trials=[
                dict(
                    id=item["id"],
                    category=item["category"],
                    path=item["path"],
                    sha256=item["sha256"],
                    prompt="Task " + item["id"],
                )
                for item in items
            ],
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            upstream = root / "upstream"
            for target in (
                t_detach,
                t_exit_fail,
                t_crash,
                t_bootstrap,
                t_bad_json,
                t_non_obj,
                t_post_fail,
                t_interrupted,
                t_forged_infra,
                t_over_turns,
            ):
                tfile = upstream / target["path"]
                tfile.parent.mkdir(parents=True, exist_ok=True)
                eval_cmd = "echo true" if target["id"] == t_over_turns["id"] else "echo false"
                tfile.write_text(
                    json.dumps(
                        dict(
                            id=target["id"],
                            instruction="Task " + target["id"],
                            before_grading_delay_seconds=0,
                            evaluator=[[eval_cmd, 100]],
                        )
                    ),
                    encoding="utf-8",
                )
            (upstream / "vm_files/server").mkdir(parents=True)
            (upstream / "vm_files/server/main.py").write_text("# stub\n", encoding="utf-8")

            work = root / "work"
            (work / "templates/LiveStageMacArena.utm").mkdir(parents=True)
            (work / "templates/LiveStageMacArena.utm/config.plist").write_text(
                "plist", encoding="utf-8"
            )
            (work / "guest_key").write_text("key", encoding="utf-8")
            runs_root = root / "out/runs"
            bin_dir = root / "bin"
            bin_dir.mkdir()

            # 1) Adapter attempts to spawn a detached worker (start_new_session=True) and exits 0.
            detach_script = bin_dir / "detach.py"
            detach_script.write_text(
                "#!/usr/bin/env python3\n"
                "import json, pathlib, subprocess, sys\n"
                "code = 'import os, time; print(\"DETACHED_PID=\" + str(os.getpid()), flush=True); time.sleep(30)'\n"
                "try:\n"
                "    p = subprocess.Popen([sys.executable, '-c', code], start_new_session=True)\n"
                "    print('DETACH_ALLOWED', p.pid, flush=True)\n"
                "except PermissionError:\n"
                "    p = subprocess.Popen([sys.executable, '-c', code])\n"
                "    print('DETACH_BLOCKED', p.pid, flush=True)\n"
                "import time; time.sleep(0.2)\n"
                "pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
                "    'status': 'completed', 'turns': 1, 'actions': 1,\n"
                "    'elapsed_ms': 200, 'input_tokens': 10, 'cache_read_tokens': 0, 'output_tokens': 5\n"
                "}))\n",
                encoding="utf-8",
            )
            detach_script.chmod(0o755)

            # 2) Adapter writes status='failed' after actions and exits nonzero (code 1).
            exit_fail_script = bin_dir / "exit_fail.py"
            exit_fail_script.write_text(
                "#!/usr/bin/env python3\n"
                "import json, pathlib, sys\n"
                "pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
                "    'status': 'failed', 'turns': 4, 'actions': 9,\n"
                "    'elapsed_ms': 1200, 'input_tokens': 80, 'cache_read_tokens': 20, 'output_tokens': 15\n"
                "}))\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            exit_fail_script.chmod(0o755)

            # 3) Adapter crashes mid-trial (code 2) without valid terminal status.
            crash_script = bin_dir / "crash.py"
            crash_script.write_text(
                "#!/usr/bin/env python3\n"
                "import json, pathlib, sys\n"
                "pathlib.Path(sys.argv[2]).write_text(json.dumps({'turns': 2, 'actions': 5}))\n"
                "raise RuntimeError('unhandled agent crash after 5 actions')\n",
                encoding="utf-8",
            )
            crash_script.chmod(0o755)

            # 4) Pre-action provider bootstrap error (0 turns, 0 actions, status='infra_failed').
            boot_script = bin_dir / "boot_fail.py"
            boot_script.write_text(
                "#!/usr/bin/env python3\n"
                "import json, pathlib, sys\n"
                "pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
                "    'status': 'infra_failed', 'turns': 0, 'actions': 0, 'error': 'gateway 503'\n"
                "}))\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            boot_script.chmod(0o755)

            # 5) Zero-exit adapter writing malformed JSON.
            bad_json_script = bin_dir / "bad_json.py"
            bad_json_script.write_text(
                "#!/usr/bin/env python3\n"
                "import pathlib, sys\n"
                "pathlib.Path(sys.argv[2]).write_text('{malformed json')\n",
                encoding="utf-8",
            )
            bad_json_script.chmod(0o755)

            # 6) Zero-exit adapter writing non-object JSON ([] / null).
            non_obj_script = bin_dir / "non_obj.py"
            non_obj_script.write_text(
                "#!/usr/bin/env python3\n"
                "import pathlib, sys\n"
                "pathlib.Path(sys.argv[2]).write_text('[1, 2, 3]')\n",
                encoding="utf-8",
            )
            non_obj_script.chmod(0o755)

            # 7) Adapter claiming infra_failed with non-integer string counters ('1'):
            #    must NOT become retryable infra_failed.
            forged_infra_script = bin_dir / "forged_infra.py"
            forged_infra_script.write_text(
                "#!/usr/bin/env python3\n"
                "import json, pathlib, sys\n"
                "pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
                "    'status': 'infra_failed', 'turns': '1', 'actions': '1'\n"
                "}))\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            forged_infra_script.chmod(0o755)

            # 8) Adapter completing guest goal in 61 turns (exceeding max_turns=60 within time cap):
            #    must preserve turns=61 uncapped and finalize with score=0.
            over_turns_script = bin_dir / "over_turns.py"
            over_turns_script.write_text(
                "#!/usr/bin/env python3\n"
                "import json, pathlib, sys\n"
                "pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
                "    'status': 'completed', 'turns': 61, 'actions': 75,\n"
                "    'elapsed_ms': 900, 'input_tokens': 200, 'cache_read_tokens': 100, 'output_tokens': 30\n"
                "}))\n",
                encoding="utf-8",
            )
            over_turns_script.chmod(0o755)

            if not Path("/usr/bin/sandbox-exec").is_file():
                stub_sb = bin_dir / "stub-sandbox.sh"
                stub_sb.write_text('#!/bin/sh\nshift 2\nexec "$@"\n', encoding="utf-8")
                stub_sb.chmod(0o755)
                sandbox_patch = mock.patch.object(runner, "SANDBOX_EXEC", stub_sb)
            else:
                sandbox_patch = ctxlib.nullcontext()

            real_run = subprocess.run

            def fake_run(cmd, *args, **kwargs):
                if cmd and cmd[0] in ("/usr/bin/scp", "/usr/bin/ssh"):
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                return real_run(cmd, *args, **kwargs)

            checked_worker_before_eval = False
            fail_final_screenshot = False

            def fake_http(ip, endpoint, payload=None, timeout=30.0):
                nonlocal checked_worker_before_eval
                if endpoint == "/screenshot":
                    if fail_final_screenshot:
                        raise OSError("guest screenshot failed after adapter actions")
                    return b"png"
                if endpoint == "/run_bash_script":
                    detach_folder = runs_root / "openjiuwen" / t_detach["id"]
                    logs = list(detach_folder.glob("attempt-*/adapter.log"))
                    if logs and not checked_worker_before_eval:
                        lines = logs[0].read_text(encoding="utf-8").splitlines()
                        pid_line = next(x for x in lines if x.startswith("DETACHED_PID="))
                        wpid = int(pid_line.split("=", 1)[1])
                        with self.assertRaises(ProcessLookupError):
                            os.kill(wpid, 0)
                        if Path("/usr/bin/sandbox-exec").is_file():
                            self.assertTrue(any(x.startswith("DETACH_BLOCKED") for x in lines))
                        checked_worker_before_eval = True
                    out_str = "true" if payload and "true" in str(payload.get("script")) else "false"
                    return json.dumps({"status": "success", "output": out_str, "returncode": 0}).encode()
                return json.dumps({"status": "success", "output": "false", "returncode": 0}).encode()

            by_id = {t["id"]: t for t in plan_data["trials"]}
            with (
                sandbox_patch,
                mock.patch.object(runner, "utmctl", return_value="192.0.2.10"),
                mock.patch.object(runner, "guest_http", side_effect=fake_http),
                mock.patch.object(runner, "probe_guest_cdp", return_value=""),
                mock.patch.object(runner.subprocess, "run", side_effect=fake_run),
            ):
                for uid, script in (
                    (t_detach["id"], detach_script),
                    (t_exit_fail["id"], exit_fail_script),
                    (t_crash["id"], crash_script),
                    (t_bad_json["id"], bad_json_script),
                    (t_non_obj["id"], non_obj_script),
                    (t_forged_infra["id"], forged_infra_script),
                    (t_over_turns["id"], over_turns_script),
                ):
                    runner.run_single_trial(
                        upstream=upstream,
                        work=work,
                        runs_root=runs_root,
                        product="openjiuwen",
                        product_meta=product_meta,
                        profile=profile,
                        trial_spec=by_id[uid],
                        ov=None,
                        template_name="LiveStageMacArena",
                        adapter_cmd=str(script),
                    )
                with self.assertRaisesRegex(runner.InfraBootstrapError, "gateway 503"):
                    runner.run_single_trial(
                        upstream=upstream,
                        work=work,
                        runs_root=runs_root,
                        product="openjiuwen",
                        product_meta=product_meta,
                        profile=profile,
                        trial_spec=by_id[t_bootstrap["id"]],
                        ov=None,
                        template_name="LiveStageMacArena",
                        adapter_cmd=str(boot_script),
                    )

                # Post-action screenshot failure after an established attempt must NOT write
                # infra_failed or permit an automatic retry on resume.
                shot_calls = 0

                def fail_second_shot(ip, endpoint, payload=None, timeout=30.0):
                    nonlocal shot_calls
                    if endpoint == "/screenshot":
                        shot_calls += 1
                        if shot_calls >= 2:
                            raise OSError("post-action screenshot disconnect")
                        return b"png"
                    return json.dumps({"status": "success", "output": "false", "returncode": 0}).encode()

                with (
                    mock.patch.object(runner, "guest_http", side_effect=fail_second_shot),
                    self.assertRaisesRegex(OSError, "post-action screenshot"),
                ):
                    runner.run_single_trial(
                        upstream=upstream,
                        work=work,
                        runs_root=runs_root,
                        product="openjiuwen",
                        product_meta=product_meta,
                        profile=profile,
                        trial_spec=by_id[t_post_fail["id"]],
                        ov=None,
                        template_name="LiveStageMacArena",
                        adapter_cmd=str(exit_fail_script),
                    )

            self.assertTrue(checked_worker_before_eval)
            r_exit = json.loads(
                (runs_root / "openjiuwen" / t_exit_fail["id"] / "result.json").read_bytes()
            )
            self.assertEqual(r_exit["trial"]["status"], "failed")
            self.assertEqual(r_exit["trial"]["turns"], 4)
            self.assertEqual(r_exit["trial"]["actions"], 9)

            r_crash = json.loads(
                (runs_root / "openjiuwen" / t_crash["id"] / "result.json").read_bytes()
            )
            self.assertEqual(r_crash["trial"]["status"], "failed")
            self.assertEqual(r_crash["trial"]["turns"], 2)
            self.assertEqual(r_crash["trial"]["actions"], 5)

            for bad_uid in (t_bad_json["id"], t_non_obj["id"], t_forged_infra["id"]):
                r_bad = json.loads(
                    (runs_root / "openjiuwen" / bad_uid / "result.json").read_bytes()
                )
                self.assertNotEqual(r_bad.get("status"), "infra_failed")
                self.assertEqual(r_bad["trial"]["status"], "failed")
                self.assertEqual(r_bad["trial"]["score"], 0)

            r_over_turns = json.loads(
                (runs_root / "openjiuwen" / t_over_turns["id"] / "result.json").read_bytes()
            )
            self.assertEqual(r_over_turns["trial"]["turns"], 61)
            self.assertEqual(r_over_turns["trial"]["score"], 0)
            self.assertEqual(r_over_turns["trial"]["upstream_score"], 0)
            self.assertEqual(r_over_turns["trial"]["status"], "max_turns")

            r_post = json.loads(
                (runs_root / "openjiuwen" / t_post_fail["id"] / "result.json").read_bytes()
            )
            self.assertEqual(r_post["status"], "post_action_failed")
            self.assertTrue((runs_root / "openjiuwen" / t_post_fail["id"] / "attempt.json").is_file())

            # Simulate process interruption right after adapter launch (durable attempt.json only).
            interrupted_dir = runs_root / "openjiuwen" / t_interrupted["id"]
            interrupted_dir.mkdir(parents=True, exist_ok=True)
            (interrupted_dir / "attempt.json").write_text('{"state":"established"}\n', encoding="utf-8")

            r_boot = json.loads(
                (runs_root / "openjiuwen" / t_bootstrap["id"] / "result.json").read_bytes()
            )
            self.assertEqual(r_boot["status"], "infra_failed")
            self.assertFalse(
                (runs_root / "openjiuwen" / t_bootstrap["id"] / "attempt.json").exists()
            )

            # Resume preserves completed/failed/crashed/malformed-output product trials and
            # retries ONLY the pre-action bootstrap failure.
            todo = macarena.pending(
                plan_data,
                runs_root,
                "openjiuwen",
                [
                    t_detach["id"],
                    t_exit_fail["id"],
                    t_crash["id"],
                    t_bad_json["id"],
                    t_non_obj["id"],
                    t_forged_infra["id"],
                    t_over_turns["id"],
                    t_bootstrap["id"],
                ],
                profile=profile,
                product_meta=product_meta,
            )
            self.assertEqual(todo, [t_bootstrap["id"]])

            # Both post-action failures and interrupted established attempts refuse automatic retry.
            for blocked_uid in (t_post_fail["id"], t_interrupted["id"]):
                with self.assertRaisesRegex(ValueError, "refusing automatic retry"):
                    macarena.pending(
                        plan_data,
                        runs_root,
                        "openjiuwen",
                        [blocked_uid],
                        profile=profile,
                        product_meta=product_meta,
                    )
