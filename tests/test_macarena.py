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
                child_pid_file = Path("child.pid").resolve()
                hanging_adapter.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, pathlib, subprocess, sys\n"
                    "child = subprocess.Popen([\n"
                    "    sys.executable, '-c',\n"
                    "    'import json, os, pathlib, sys, time; '\n"
                    "    'pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); '\n"
                    "    'pathlib.Path(sys.argv[2]).write_text(json.dumps({\"turns\": 3, \"actions\": 4})); '\n"
                    "    'time.sleep(30)',\n"
                    f"    {str(child_pid_file)!r}, sys.argv[2]\n"
                    "])\n"
                    "child.wait()\n",
                    encoding="utf-8",
                )
                hanging_adapter.chmod(0o755)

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
                child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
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
                with self.assertRaisesRegex(ValueError, "Elapsed duration|timeout or over-budget"):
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
