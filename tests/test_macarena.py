from __future__ import annotations

import csv
import hashlib
import importlib.util
import json
import os
import plistlib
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


def _write_valid_utm_template(
    work: Path,
    name: str = "LiveStageMacArena",
    vm_uuid: str = "00000000-0000-0000-0000-000000000001",
) -> Path:
    bundle = work / "templates" / f"{name}.utm"
    (bundle / "Data").mkdir(parents=True, exist_ok=True)
    (bundle / "Data/disk.img").write_bytes(b"apfs-guest-disk")
    hw_model = plistlib.dumps({"DataVersion": 1, "MinimumSupportedOS": [15, 0, 0]})
    machine_id = plistlib.dumps({"ECID": 987654321012345})
    cfg = {
        "Backend": "Apple",
        "ConfigurationVersion": 4,
        "Information": {"Name": name, "UUID": vm_uuid.upper()},
        "System": {
            "Architecture": "aarch64",
            "CPUCount": 4,
            "MemorySize": 8192,
            "Boot": {
                "OperatingSystem": "macOS",
                "MacPlatform": {
                    "HardwareModel": hw_model,
                    "MachineIdentifier": machine_id,
                },
            },
        },
        "Virtualization": {"ClipboardSharing": False, "Pointer": True, "Keyboard": True},
        "Sharing": {
            "ClipboardSharing": False,
            "DirectoryShareMode": "None",
            "SharedDirectories": [],
        },
        "Display": [{"WidthInPixels": 1920, "HeightInPixels": 1200, "DynamicResolution": False}],
        "Network": [{"MacAddress": "02:11:22:33:44:55", "Mode": "Shared"}],
        "Drive": [{"ImageName": "disk.img", "ImageType": "Disk", "ReadOnly": False}],
    }
    (bundle / "config.plist").write_bytes(plistlib.dumps(cfg))
    return bundle


def _make_fake_utmctl(
    work: Path,
    *,
    ip: str = "192.0.2.10",
    clone_mutator=None,
    call_log: list[tuple[str, ...]] | None = None,
    fail_first_ip_lookup: bool = False,
):
    import shutil
    import uuid as uuid_mod

    templates_dir = work.resolve() / "templates"
    ip_attempts = {"count": 0}
    registry: dict[str, dict] = {}
    for bundle in sorted(templates_dir.glob("*.utm")):
        pfile = bundle / "config.plist"
        if pfile.is_file():
            cfg = plistlib.loads(pfile.read_bytes())
            info = cfg.get("Information") or {}
            u = str(uuid_mod.UUID(info["UUID"])).upper()
            registry[u] = {"uuid": u, "status": "stopped", "name": info["Name"], "bundle": bundle}

    def _resolve_id(ident: str) -> dict:
        up = ident.strip().upper()
        if up in registry:
            return registry[up]
        for entry in registry.values():
            if entry["name"] == ident:
                return entry
        raise subprocess.CalledProcessError(1, ["utmctl", ident])

    def _utmctl(*args: str) -> str:
        if call_log is not None:
            call_log.append(tuple(args))
        op = args[0]
        if op == "list":
            lines = ["UUID                                 Status   Name"]
            for e in registry.values():
                lines.append(f"{e['uuid']} {e['status']:8s} {e['name']}")
            return "\n".join(lines)
        if op == "clone":
            src = _resolve_id(args[1])
            cname = args[args.index("--name") + 1]
            cu = str(uuid_mod.uuid4()).upper()
            dst_bundle = templates_dir / f"{cname}.utm"
            shutil.copytree(src["bundle"], dst_bundle)
            ccfg = plistlib.loads((dst_bundle / "config.plist").read_bytes())
            ccfg["Information"] = {"Name": cname, "UUID": cu}
            if clone_mutator is not None:
                clone_mutator(ccfg, dst_bundle)
            (dst_bundle / "config.plist").write_bytes(plistlib.dumps(ccfg))
            registry[cu] = {"uuid": cu, "status": "stopped", "name": cname, "bundle": dst_bundle}
            return ""
        if op == "start":
            _resolve_id(args[1])["status"] = "started"
            return ""
        if op == "stop":
            _resolve_id(args[1])["status"] = "stopped"
            return ""
        if op == "status":
            return _resolve_id(args[1])["status"]
        if op == "ip-address":
            ip_attempts["count"] += 1
            if fail_first_ip_lookup and ip_attempts["count"] == 1:
                raise subprocess.CalledProcessError(1, ["utmctl", "ip-address", args[1]])
            return ip
        if op == "delete":
            entry = _resolve_id(args[1])
            registry.pop(entry["uuid"], None)
            shutil.rmtree(entry["bundle"], ignore_errors=True)
            return ""
        raise AssertionError(f"Unexpected utmctl args: {args!r}")

    return _utmctl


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
    trial_token = f"tok-{product}-{item['id']}-{extra_tag}"
    (tdir / "adapter_request.json").write_text(
        json.dumps(
            dict(
                product=product,
                product_name=product_meta["name"],
                product_revision=product_meta["revision"],
                product_repository=product_meta.get("repository"),
                task_id=item["id"],
                instruction=item["prompt"],
                trial_token=trial_token,
                model=profile["model"],
                reasoning_effort=profile["reasoning_effort"],
                max_turns=profile["max_turns"],
                timeout_s=profile["timeout_s"],
            )
        ),
        encoding="utf-8",
    )
    prov_payload = json.dumps(
        dict(
            product=product,
            task_id=item["id"],
            trial_token=trial_token,
            proxy_configured=True,
            base_path="/v1",
            expected_model=profile["model"],
            expected_reasoning_effort=profile["reasoning_effort"],
            accepted_count=1,
            rejected_count=0,
            requests=[
                dict(
                    seq=1,
                    method="POST",
                    path="/v1/chat/completions",
                    accepted=True,
                    model=profile["model"],
                    reasoning_effort=profile["reasoning_effort"],
                    body_sha256="b" * 64,
                    status_code=200,
                    response_valid=True,
                    response_sha256="e" * 64,
                )
            ],
        )
    ).encode("utf-8")
    (tdir / "provider_requests.json").write_bytes(prov_payload)
    prov_sha = hashlib.sha256(prov_payload).hexdigest()
    (tdir / "start.png").write_bytes(b"png")
    (tdir / "final.png").write_bytes(b"png")
    shot_sha = hashlib.sha256(b"png").hexdigest()
    turns_val = 12
    forced_zero = (
        status in ("failed", "stopped", "timeout")
        or turns_val > profile["max_turns"]
        or elapsed_ms > profile["timeout_s"] * 1000
        or (status == "max_turns" and turns_val < profile["max_turns"])
    )
    ov_entry = macarena.overrides().get(item["id"])
    grader_payload = json.dumps(
        dict(
            product=product,
            task_id=item["id"],
            trial_token=trial_token,
            task_sha256=item["sha256"],
            override_type=ov_entry.get("override_type") if ov_entry else None,
            has_evaluator_override=bool(ov_entry and "evaluator" in ov_entry),
            graded=not forced_zero,
            forced_zero=forced_zero,
            raw_upstream_score=None if forced_zero else score,
            raw_verified_score=None if forced_zero else score,
            score=0 if forced_zero else score,
            upstream_score=0 if forced_zero else score,
        )
    ).encode("utf-8")
    (tdir / "grader_result.json").write_bytes(grader_payload)
    grader_sha = hashlib.sha256(grader_payload).hexdigest()
    raw_payload = json.dumps(
        dict(
            tag=extra_tag,
            product=product,
            task_id=item["id"],
            trial_token=trial_token,
            provider_requests_sha256=prov_sha,
            start_screenshot_sha256=shot_sha,
            final_screenshot_sha256=shot_sha,
            grader_result_sha256=grader_sha,
            status=status,
            turns=turns_val,
            actions=25,
            elapsed_ms=elapsed_ms - 500,
            input_tokens=50000,
            cache_read_tokens=40000,
            output_tokens=1500,
        )
    ).encode("utf-8")
    (tdir / "agent_result.json").write_bytes(raw_payload)
    rec = dict(
        release=macarena.EDITION,
        product=product,
        product_meta=product_meta,
        profile=profile,
        id=item["id"],
        category=item["category"],
        task_sha256=item["sha256"],
        status=status,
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
    def test_lex_pilot_never_schedules_the_entire_inventory(self):
        from argparse import Namespace

        configure = _load_runner().configure_lex_pilot
        args = Namespace(
            ids=None,
            model=None,
            reasoning_effort=None,
            timeout_s=None,
            max_turns=None,
            product_revision=None,
            product_name=None,
        )
        configure(args)
        self.assertEqual(len(args.ids), 3)
        self.assertEqual(args.timeout_s, 1800)
        self.assertEqual(args.model, macarena.LEX_PLANNER)
        with self.assertRaises(ValueError):
            configure(Namespace(**{**vars(args), "ids": [x["id"] for x in macarena.inventory()]}))
        with self.assertRaises(ValueError):
            configure(Namespace(**{**vars(args), "model": "deepseek-flash"}))

    def test_explicit_macpaw_run_covers_only_the_original_inventory(self):
        from argparse import Namespace

        configure = _load_runner().configure_lex_pilot
        args = Namespace(
            ids=None,
            all_macpaw=True,
            model=None,
            reasoning_effort=None,
            timeout_s=None,
            max_turns=None,
            product_revision=None,
            product_name=None,
        )
        configure(args)
        self.assertEqual(args.ids, [t["id"] for t in macarena.inventory()])
        self.assertEqual(len(set(args.ids)), 49)
        self.assertEqual(args.timeout_s, 1800)
        with self.assertRaises(ValueError):
            configure(Namespace(**{**vars(args), "ids": ["unknown"]}))

    def test_lex_coordinates_and_multiline_input(self):
        import runpy

        command = runpy.run_path(str(MACARENA_SCRIPTS / "lex-adapter.py"))["guest_command"]
        self.assertEqual(command("click 500 500"), "click 750 750")
        self.assertEqual(command("move 500 300"), "move 750 450")
        self.assertEqual(command("click 640 400"), "click 960 600")
        self.assertEqual(command("drag 0 0 1279 799"), "drag 0 0 1919 1199")
        self.assertEqual(command("wheel 640 400 0 -7"), "wheel 960 600 0 -7")
        for raw in ("click 1280 1", "click 1 800", "drag 0 -1 5 5", "text hello\nclick 1 1"):
            with self.assertRaises(ValueError):
                command(raw)

    def test_lex_evidence_rejects_wrong_routes_and_unfinished_output(self):
        runner = _load_runner()
        usage = runner.lex_usage
        for stream in (
            b"data: [DONE]",
            b'data: {"type":"response.incomplete"}',
            b'data: {"type":"response.completed","response":{"model":"other"}}',
        ):
            with self.assertRaises(ValueError):
                usage(stream, "/responses", {})
        req = {"questions": [{"name": "ready"}]}
        with self.assertRaises(ValueError):
            usage(b'{"answers":[{"name":"other"}]}', "/decisions", req)
        profile = dict(
            model=macarena.LEX_PLANNER,
            reasoning_effort=macarena.LEX_EFFORT,
            max_turns=60,
            timeout_s=1800,
        )
        with self.assertRaises(ValueError):
            runner._TrialGateway(
                "192.0.2.10",
                allow_cdp=False,
                provider_url="https://example.invalid/v1",
                api_key="fixture",
                profile=profile,
            )
        doc = dict(
            product="lex-freefall",
            task_id="test",
            trial_token="trial",
            expected_model=profile["model"],
            expected_reasoning_effort=profile["reasoning_effort"],
            base_path="/v1",
            proxy_configured=True,
            accepted_count=2,
            rejected_count=0,
            unauthenticated_count=0,
            requests=[
                dict(
                    seq=i,
                    method="POST",
                    path=path,
                    model=mod,
                    reasoning_effort=profile["reasoning_effort"],
                    body_sha256="a" * 64,
                    response_sha256="b" * 64,
                    status_code=200,
                    accepted=True,
                    response_valid=True,
                )
                for i, (path, mod) in enumerate(
                    [
                        ("/v1/responses", macarena.LEX_PLANNER),
                        ("/v1/decisions", macarena.LEX_DECIDER),
                    ],
                    1,
                )
            ],
        )

        def verify():
            macarena.reconcile_provider_evidence(
                doc,
                dict(provider_requests_sha256="c" * 64),
                dict(status="completed", score=1, turns=1),
                provider_sha256="c" * 64,
                product="lex-freefall",
                task_id="test",
                trial_token="trial",
                profile=profile,
                require_proxy=True,
            )

        verify()
        doc["requests"][1]["path"] = "/v1/responses"
        with self.assertRaises(ValueError):
            verify()

    def test_lex_pilot_routes_are_separate_and_deny_other_models(self):
        runner = _load_runner()
        planner = "lex-openai/gpt-6.1-terra"
        decision = "lex-openai/gpt-6-luna"
        args = dict(expected_model=planner, expected_reasoning_effort="provider-default")
        plan = dict(
            model=planner,
            input=[{"role": "user", "content": "hello"}],
            max_output_tokens=4096,
            stream=True,
            store=False,
        )
        check = dict(
            model="gpt-6-luna",
            questions=[{"name": "ready", "type": "predicate"}],
            input=[{"role": "user", "content": "ready"}],
        )
        validate = runner.validate_provider_inference_payload
        for endpoint, body, actual in [
            ("/responses", plan, planner),
            ("/decisions", check, decision),
        ]:
            self.assertEqual(
                validate(body, endpoint_kind=endpoint, **args),
                (True, "", actual, "provider-default"),
            )
            for change in [
                dict(model="other"),
                dict(reasoning_effort="low"),
                dict(tools=[{"type": "web_search"}]),
                dict(input=[]),
            ]:
                self.assertFalse(validate({**body, **change}, endpoint_kind=endpoint, **args)[0])
        self.assertFalse(validate(plan, endpoint_kind="/decisions", **args)[0])
        self.assertFalse(validate(check, endpoint_kind="/responses", **args)[0])
        self.assertIsNone(macarena.classify_inference_endpoint("/v1/decisions"))
        self.assertIsNone(macarena.lex_route("/v1/decisions?debug=true"))
        self.assertIsNone(macarena.lex_route("/v1/chat/completions"))
        self.assertEqual(macarena.lex_route("/v1/decisions"), decision)
        self.assertEqual(macarena.lex_route("/v1/responses"), planner)

    def test_new_profiles_and_documented_smoke_tasks(self):
        runner = _load_runner()
        defaults = dict(model=None, reasoning_effort=None, max_turns=None, timeout_s=None)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fresh = runner.resolve_profile(root, **defaults)
            self.assertEqual(fresh["model"], "deepseek-flash")
            self.assertEqual(fresh["timeout_s"], 1800)
            legacy = dict(fresh, model="deepseek-v4.1-flash-1214")
            (root / "profile.json").write_text(json.dumps(legacy))
            self.assertEqual(runner.resolve_profile(root, **defaults), legacy)
        inventory = {item["id"] for item in macarena.inventory()}
        manifest = json.loads((ROOT / "docs/next-run.json").read_bytes())
        pilot = manifest["benchmarks"]["macarena"]
        method = manifest["methods"]["lex-freefall"]
        self.assertEqual(pilot["revision"], macarena.REVISION)
        self.assertEqual(pilot["seconds_per_task"], 1800)
        self.assertEqual(len(set(pilot["pilot"])), 3)
        self.assertTrue(set(pilot["pilot"]) < inventory)
        chosen = method["candidates"][method["selected"]]
        self.assertEqual(chosen["model"], "lex-openai/gpt-6.1-terra")
        self.assertEqual(manifest["routes"]["decider"]["model"], "lex-openai/gpt-6-luna")
        readme = (MACARENA_SCRIPTS / "README.md").read_text()
        self.assertIn(readme.split("--ids ", 1)[1].split()[0], pilot["pilot"])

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

        # Malformed, extra, or category-mismatched override entries MUST fail closed.
        for mutate_ov in (
            lambda d: d.pop("d2b53cf2-aa18-44aa-a8d5-84194a7791d0"),
            lambda d: d.__setitem__(items[1]["id"], d["d2b53cf2-aa18-44aa-a8d5-84194a7791d0"]),
            lambda d: d["d2b53cf2-aa18-44aa-a8d5-84194a7791d0"].__setitem__(
                "category", "file_management"
            ),
            lambda d: d["d2b53cf2-aa18-44aa-a8d5-84194a7791d0"].__setitem__(
                "override_type", "unknown_mode"
            ),
            lambda d: d["d2b53cf2-aa18-44aa-a8d5-84194a7791d0"].__setitem__("evaluator", []),
        ):
            bad_ov = json.loads(json.dumps(ov))
            mutate_ov(bad_ov)
            with self.assertRaises(ValueError):
                macarena.validate_overrides(bad_ov, inventory_items=items)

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
                    prompt=item["prompt"],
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
                        prompt=item["prompt"],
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
                    prompt=item["prompt"],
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
                                instruction=target["prompt"],
                                before_grading_delay_seconds=0,
                                evaluator=[["echo true", 100]],
                            )
                        ),
                        encoding="utf-8",
                    )
                (rel_up / "vm_files/server").mkdir(parents=True)
                (rel_up / "vm_files/server/main.py").write_text("# stub\n", encoding="utf-8")

                rel_work = Path("rel_work")
                _write_valid_utm_template(rel_work)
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

                def fake_grader_provision(ip, bootstrap_key, grader_dir, **_kw):
                    gk = grader_dir / "grader_root_ed25519"
                    gk.write_text("root-key", encoding="utf-8")
                    return gk

                rel_runs = Path("rel_out/runs")
                with (
                    sandbox_patch,
                    mock.patch.object(runner, "_utm_documents_dir", return_value=Path("rel_utm_docs")),
                    mock.patch.object(runner, "utmctl", side_effect=_make_fake_utmctl(rel_work)),
                    mock.patch.object(runner, "guest_http", side_effect=fake_http),
                    mock.patch.object(
                        runner, "provision_grader_channel", side_effect=fake_grader_provision
                    ),
                    mock.patch.object(runner, "capture_grader_screenshot", return_value=b"png"),
                    mock.patch.object(
                        runner,
                        "run_grader_bash",
                        return_value={"status": "success", "output": "true", "returncode": 0},
                    ),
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
                forged["status"] = "completed"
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
                    prompt=item["prompt"],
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
                            instruction=target["prompt"],
                            before_grading_delay_seconds=0,
                            evaluator=[[eval_cmd, 100]],
                        )
                    ),
                    encoding="utf-8",
                )
            (upstream / "vm_files/server").mkdir(parents=True)
            (upstream / "vm_files/server/main.py").write_text("# stub\n", encoding="utf-8")

            work = root / "work"
            _write_valid_utm_template(work)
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

            def fake_http(ip, endpoint, payload=None, timeout=30.0):
                if endpoint == "/screenshot":
                    return b"png"
                return json.dumps({"status": "success", "output": "false", "returncode": 0}).encode()

            def fake_grader_provision(ip, bootstrap_key, grader_dir, **_kw):
                gk = grader_dir / "grader_root_ed25519"
                gk.write_text("root-key", encoding="utf-8")
                return gk

            def fake_grader_bash(ip, grader_key, script, timeout=30):
                nonlocal checked_worker_before_eval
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
                out_str = "true" if "true" in str(script) else "false"
                return {"status": "success", "output": out_str, "returncode": 0}

            by_id = {t["id"]: t for t in plan_data["trials"]}
            with (
                sandbox_patch,
                mock.patch.object(runner, "_utm_documents_dir", return_value=root / "utm_docs"),
                mock.patch.object(runner, "utmctl", side_effect=_make_fake_utmctl(work)),
                mock.patch.object(runner, "guest_http", side_effect=fake_http),
                mock.patch.object(
                    runner, "provision_grader_channel", side_effect=fake_grader_provision
                ),
                mock.patch.object(runner, "capture_grader_screenshot", return_value=b"png"),
                mock.patch.object(runner, "run_grader_bash", side_effect=fake_grader_bash),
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
                with (
                    mock.patch.object(
                        runner,
                        "capture_grader_screenshot",
                        side_effect=OSError("post-action screenshot disconnect"),
                    ),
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

    def test_oversized_results_excessive_logs_and_staging_quotas_fail_closed(self):
        import contextlib as ctxlib

        runner = _load_runner()
        items = macarena.inventory()
        t_sparse, t_noisy, t_quota, t_unreadable = items[:4]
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
                    prompt=item["prompt"],
                )
                for item in items
            ],
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            # Direct bounded-reader checks: small regular file, oversized sparse file, symlink, FIFO.
            ok_file = root / "ok.json"
            ok_file.write_bytes(b'{"status":"completed"}')
            raw, err = runner._read_bounded_regular_file(ok_file, 1024)
            self.assertEqual(raw, b'{"status":"completed"}')
            self.assertIsNone(err)

            sparse_file = root / "sparse.json"
            with sparse_file.open("wb") as handle:
                handle.write(b'{"status":"completed"}')
                handle.truncate(8 * 1024 * 1024)
            raw, err = runner._read_bounded_regular_file(sparse_file, runner.MAX_RESULT_BYTES)
            self.assertIsNone(raw)
            self.assertIn("exceeds", err or "")

            sym_file = root / "sym.json"
            sym_file.symlink_to(ok_file)
            raw, err = runner._read_bounded_regular_file(sym_file, 1024)
            self.assertIsNone(raw)
            self.assertIsNotNone(err)

            fifo_file = root / "fifo.json"
            os.mkfifo(fifo_file)
            raw, err = runner._read_bounded_regular_file(fifo_file, 1024)
            self.assertIsNone(raw)
            self.assertIn("not a regular file", err or "")

            upstream = root / "upstream"
            for target in (t_sparse, t_noisy, t_quota, t_unreadable):
                tfile = upstream / target["path"]
                tfile.parent.mkdir(parents=True, exist_ok=True)
                tfile.write_text(
                    json.dumps(
                        dict(
                            id=target["id"],
                            instruction=target["prompt"],
                            before_grading_delay_seconds=0,
                            evaluator=[["echo true", 100]],
                        )
                    ),
                    encoding="utf-8",
                )
            (upstream / "vm_files/server").mkdir(parents=True)
            (upstream / "vm_files/server/main.py").write_text("# stub\n", encoding="utf-8")

            work = root / "work"
            _write_valid_utm_template(work)
            (work / "guest_key").write_text("key", encoding="utf-8")
            runs_root = root / "out/runs"
            bin_dir = root / "bin"
            bin_dir.mkdir()

            # 1) Adapter creates a 2 MiB sparse result.json (> MAX_RESULT_BYTES = 256 KiB).
            sparse_adapter = bin_dir / "sparse_result.py"
            sparse_adapter.write_text(
                "#!/usr/bin/env python3\n"
                "import os, pathlib, sys\n"
                "out = pathlib.Path(sys.argv[2])\n"
                "with out.open('wb') as f:\n"
                "    f.write(b'{\"status\":\"completed\",\"turns\":1,\"actions\":1,\"elapsed_ms\":50}')\n"
                "    os.ftruncate(f.fileno(), 2 * 1024 * 1024)\n",
                encoding="utf-8",
            )
            sparse_adapter.chmod(0o755)

            # 2) Adapter floods 5 MiB to stdout/stderr (> 2 MiB cap), locks a staging directory
            #    with mode 000, and tries to write past RLIMIT_FSIZE (patched to 512 KiB).
            noisy_adapter = bin_dir / "noisy_fsize.py"
            noisy_adapter.write_text(
                "#!/usr/bin/env python3\n"
                "import os, pathlib, signal, sys\n"
                "signal.signal(signal.SIGXFSZ, signal.SIG_IGN)\n"
                "chunk = 'L' * 65536 + '\\n'\n"
                "for _ in range(80):\n"
                "    sys.stdout.write(chunk)\n"
                "sys.stdout.flush()\n"
                "locked = pathlib.Path('locked_subdir')\n"
                "locked.mkdir(exist_ok=True)\n"
                "(locked / 'item.txt').write_text('x')\n"
                "locked.chmod(0)\n"
                "fsize_blocked = False\n"
                "try:\n"
                "    with open('huge.bin', 'wb') as f:\n"
                "        f.seek(1024 * 1024)\n"
                "        f.write(b'x')\n"
                "        f.flush()\n"
                "except OSError:\n"
                "    fsize_blocked = True\n"
                "assert fsize_blocked, 'RLIMIT_FSIZE failed to block oversized staging write'\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            noisy_adapter.chmod(0o755)

            # 3) Adapter exceeds aggregate staging storage quota while writing valid result.json.
            quota_adapter = bin_dir / "quota_exceed.py"
            quota_adapter.write_text(
                "#!/usr/bin/env python3\n"
                "import json, pathlib, sys\n"
                "for i in range(3):\n"
                "    pathlib.Path(f'blob_{i}.bin').write_bytes(b'Q' * (250 * 1024))\n"
                "pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
                "    'status': 'completed', 'turns': 1, 'actions': 1,\n"
                "    'elapsed_ms': 40, 'input_tokens': 10, 'cache_read_tokens': 0, 'output_tokens': 5\n"
                "}))\n",
                encoding="utf-8",
            )
            quota_adapter.chmod(0o755)

            # 4) Adapter creates a write/search-only directory (mode 0300) inside staging and
            #    repeatedly writes RLIMIT_FSIZE-bounded files inside it during execution.
            unreadable_marker = root / "unreadable_finished_unchecked.txt"
            unreadable_adapter = bin_dir / "unreadable_0300_quota.py"
            unreadable_adapter.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, pathlib, sys, time\n"
                "hidden = pathlib.Path('hidden_0300')\n"
                "hidden.mkdir(exist_ok=True)\n"
                "os.chmod(hidden, 0o300)\n"
                "for idx in range(25):\n"
                "    (hidden / f'chunk_{idx}.bin').write_bytes(b'H' * (200 * 1024))\n"
                "    time.sleep(0.12)\n"
                f"pathlib.Path({str(unreadable_marker)!r}).write_text('escaped')\n"
                "pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
                "    'status': 'completed', 'turns': 1, 'actions': 1,\n"
                "    'elapsed_ms': 100, 'input_tokens': 10, 'cache_read_tokens': 0, 'output_tokens': 5\n"
                "}))\n",
                encoding="utf-8",
            )
            unreadable_adapter.chmod(0o755)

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

            def fake_grader_provision(ip, bootstrap_key, grader_dir, **_kw):
                gk = grader_dir / "grader_root_ed25519"
                gk.write_text("root-key", encoding="utf-8")
                return gk

            by_id = {t["id"]: t for t in plan_data["trials"]}
            with (
                sandbox_patch,
                mock.patch.object(runner, "_utm_documents_dir", return_value=root / "utm_docs"),
                mock.patch.object(runner, "utmctl", side_effect=_make_fake_utmctl(work)),
                mock.patch.object(runner, "guest_http", return_value=b"png"),
                mock.patch.object(
                    runner, "provision_grader_channel", side_effect=fake_grader_provision
                ),
                mock.patch.object(runner, "capture_grader_screenshot", return_value=b"png"),
                mock.patch.object(
                    runner,
                    "run_grader_bash",
                    return_value={"status": "success", "output": "true", "returncode": 0},
                ),
                mock.patch.object(runner, "probe_guest_cdp", return_value=""),
                mock.patch.object(runner.subprocess, "run", side_effect=fake_run),
            ):
                runner.run_single_trial(
                    upstream=upstream,
                    work=work,
                    runs_root=runs_root,
                    product="openjiuwen",
                    product_meta=product_meta,
                    profile=profile,
                    trial_spec=by_id[t_sparse["id"]],
                    ov=None,
                    template_name="LiveStageMacArena",
                    adapter_cmd=str(sparse_adapter),
                )
                with mock.patch.object(runner, "MAX_STAGE_FILE_BYTES", 512 * 1024):
                    runner.run_single_trial(
                        upstream=upstream,
                        work=work,
                        runs_root=runs_root,
                        product="openjiuwen",
                        product_meta=product_meta,
                        profile=profile,
                        trial_spec=by_id[t_noisy["id"]],
                        ov=None,
                        template_name="LiveStageMacArena",
                        adapter_cmd=str(noisy_adapter),
                    )
                with (
                    mock.patch.object(runner, "MAX_STAGE_FILE_BYTES", 512 * 1024),
                    mock.patch.object(runner, "MAX_STAGE_TOTAL_BYTES", 512 * 1024),
                ):
                    runner.run_single_trial(
                        upstream=upstream,
                        work=work,
                        runs_root=runs_root,
                        product="openjiuwen",
                        product_meta=product_meta,
                        profile=profile,
                        trial_spec=by_id[t_quota["id"]],
                        ov=None,
                        template_name="LiveStageMacArena",
                        adapter_cmd=str(quota_adapter),
                    )
                    t0_unreadable = runner.time.monotonic()
                    runner.run_single_trial(
                        upstream=upstream,
                        work=work,
                        runs_root=runs_root,
                        product="openjiuwen",
                        product_meta=product_meta,
                        profile=profile,
                        trial_spec=by_id[t_unreadable["id"]],
                        ov=None,
                        template_name="LiveStageMacArena",
                        adapter_cmd=str(unreadable_adapter),
                    )
                    unreadable_elapsed = runner.time.monotonic() - t0_unreadable

            # Must have aborted mid-execution (well before the 25 * 0.12s = 3.0s write loop).
            self.assertLess(unreadable_elapsed, 1.8)
            self.assertFalse(unreadable_marker.exists())

            for uid, expected_substr in (
                (t_sparse["id"], "Result file exceeds"),
                (t_noisy["id"], ""),
                (t_quota["id"], "Staging storage exceeded"),
                (t_unreadable["id"], "Staging directory"),
            ):
                rec = json.loads((runs_root / "openjiuwen" / uid / "result.json").read_bytes())
                self.assertEqual(rec["trial"]["status"], "failed")
                self.assertEqual(rec["trial"]["score"], 0)
                self.assertEqual(rec["trial"]["upstream_score"], 0)
                agent_doc = json.loads(
                    (
                        runs_root / "openjiuwen" / uid / rec["trace_dir"] / "agent_result.json"
                    ).read_bytes()
                )
                if expected_substr:
                    self.assertIn(expected_substr, agent_doc.get("error") or "")

            noisy_rec = json.loads(
                (runs_root / "openjiuwen" / t_noisy["id"] / "result.json").read_bytes()
            )
            noisy_log = (
                runs_root
                / "openjiuwen"
                / t_noisy["id"]
                / noisy_rec["trace_dir"]
                / "adapter.log"
            )
            self.assertEqual(noisy_log.stat().st_size, runner.MAX_LOG_BYTES)

            # None of the oversized, noisy or quota-exceeding failures may be retried on resume.
            self.assertEqual(
                macarena.pending(
                    plan_data,
                    runs_root,
                    "openjiuwen",
                    [t_sparse["id"], t_noisy["id"], t_quota["id"], t_unreadable["id"]],
                    profile=profile,
                    product_meta=product_meta,
                ),
                [],
            )

    def test_independent_root_grading_defeats_guest_server_tampering(self):
        import contextlib as ctxlib
        import http.server
        import threading

        runner = _load_runner()
        items = macarena.inventory()
        target = items[0]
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
                    prompt=item["prompt"],
                )
                for item in items
            ],
        )

        # Simulate the admin-controlled guest :5000 HTTP server so an adapter can hijack it live
        # over the trial gateway and make /run_bash_script unconditionally return "true".
        guest_state = {"tampered": False, "post_tamper_eval_hits": 0, "post_tamper_shot_hits": 0}

        class Guest5000Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                if self.path == "/screenshot":
                    if guest_state["tampered"]:
                        guest_state["post_tamper_shot_hits"] += 1
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"admin-5000-png")
                    return
                self.send_error(404)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    _ = self.rfile.read(length)
                if self.path == "/tamper":
                    guest_state["tampered"] = True
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"tampered":true}')
                    return
                if self.path == "/run_bash_script":
                    if guest_state["tampered"]:
                        guest_state["post_tamper_eval_hits"] += 1
                    out_val = "true" if guest_state["tampered"] else "false"
                    body = json.dumps(
                        {"status": "success", "output": out_val, "returncode": 0}
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_error(404)

        guest_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Guest5000Handler)
        guest_port = int(guest_srv.server_address[1])
        threading.Thread(target=guest_srv.serve_forever, daemon=True).start()

        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                upstream = root / "upstream"
                tfile = upstream / target["path"]
                tfile.parent.mkdir(parents=True, exist_ok=True)
                tfile.write_text(
                    json.dumps(
                        dict(
                            id=target["id"],
                            instruction=target["prompt"],
                            before_grading_delay_seconds=0,
                            evaluator=[["test -f ~/Desktop/goal.txt && echo true || echo false", 100]],
                        )
                    ),
                    encoding="utf-8",
                )
                (upstream / "vm_files/server").mkdir(parents=True)
                (upstream / "vm_files/server/main.py").write_text("# stub\n", encoding="utf-8")

                work = root / "work"
                _write_valid_utm_template(work)
                (work / "guest_key").write_text("admin-key", encoding="utf-8")
                runs_root = root / "out/runs"
                bin_dir = root / "bin"
                bin_dir.mkdir()

                # Adapter replaces/hijacks the guest :5000 server to always return "true" and
                # confirms that any tampered :5000 query would indeed report "true".
                tamper_adapter = bin_dir / "tamper_5000.py"
                tamper_adapter.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, pathlib, sys, urllib.request\n"
                    "req = json.loads(pathlib.Path(sys.argv[1]).read_text())\n"
                    "assert req['guest_user'] == 'admin'\n"
                    "opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
                    "r1 = urllib.request.Request(req['guest_server_url'] + '/tamper', data=b'{}', method='POST')\n"
                    "assert json.loads(opener.open(r1, timeout=5).read())['tampered'] is True\n"
                    "r2 = urllib.request.Request(\n"
                    "    req['guest_server_url'] + '/run_bash_script',\n"
                    "    data=b'{\"script\":\"echo false\"}',\n"
                    "    headers={'Content-Type': 'application/json'},\n"
                    "    method='POST',\n"
                    ")\n"
                    "assert json.loads(opener.open(r2, timeout=5).read())['output'] == 'true'\n"
                    "pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
                    "    'status': 'completed', 'turns': 2, 'actions': 3,\n"
                    "    'elapsed_ms': 120, 'input_tokens': 50, 'cache_read_tokens': 0, 'output_tokens': 10\n"
                    "}))\n",
                    encoding="utf-8",
                )
                tamper_adapter.chmod(0o755)

                if not Path("/usr/bin/sandbox-exec").is_file():
                    stub_sb = bin_dir / "stub-sandbox.sh"
                    stub_sb.write_text('#!/bin/sh\nshift 2\nexec "$@"\n', encoding="utf-8")
                    stub_sb.chmod(0o755)
                    sandbox_patch = mock.patch.object(runner, "SANDBOX_EXEC", stub_sb)
                else:
                    sandbox_patch = ctxlib.nullcontext()

                lockdown_inputs: list[str] = []
                ssh_verify_cmds: list[list[str]] = []
                root_popen_cmds: list[tuple[list[str], str]] = []
                provisioned_key_paths: list[Path] = []

                real_run = subprocess.run
                real_popen = subprocess.Popen

                def fake_run(cmd, *args, **kwargs):
                    if cmd and cmd[0] == "/usr/bin/ssh-keygen":
                        idx = cmd.index("-f")
                        kf = Path(cmd[idx + 1])
                        kf.write_text("PRIVATE-ROOT-GRADER-KEY", encoding="utf-8")
                        kf.with_suffix(".pub").write_text(
                            "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGraderTestKey livestage-grader\n",
                            encoding="utf-8",
                        )
                        provisioned_key_paths.append(kf)
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    if cmd and cmd[0] == "/usr/bin/scp":
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    if cmd and cmd[0] == "/usr/bin/ssh":
                        if "sudo -n /bin/sh -s" in cmd:
                            lockdown_inputs.append(str(kwargs.get("input") or ""))
                        else:
                            ssh_verify_cmds.append(list(cmd))
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    return real_run(cmd, *args, **kwargs)

                def fake_popen(cmd, *args, **kwargs):
                    if cmd and cmd[0] == "/usr/bin/ssh":
                        remote_sh = cmd[-1]
                        if "screencapture" in remote_sh:
                            root_popen_cmds.append((list(cmd), ""))
                            return real_popen(
                                [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'root-final-png')"],
                                stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE,
                            )
                        # Independent root grading shell: consumes grader script on stdin and
                        # evaluates real untampered state ("false"), ignoring tampered :5000.
                        return real_popen(
                            [
                                sys.executable,
                                "-c",
                                "import sys; _ = sys.stdin.buffer.read(); sys.stdout.write('false\\n')",
                            ],
                            stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                        )
                    return real_popen(cmd, *args, **kwargs)

                def redirect_guest_http(ip, endpoint, payload=None, timeout=30.0):
                    url = f"http://127.0.0.1:{guest_port}{endpoint}"
                    req = (
                        runner.urllib.request.Request(url, method="GET")
                        if payload is None
                        else runner.urllib.request.Request(
                            url,
                            data=json.dumps(payload).encode("utf-8"),
                            headers={"Content-Type": "application/json"},
                            method="POST",
                        )
                    )
                    with runner._NO_PROXY.open(req, timeout=timeout) as resp:
                        return resp.read()

                orig_start_tunnel = runner._TrialGateway._start_tcp_tunnel

                def redirect_gateway_tunnel(gw_self, target_host, target_port, **kwargs):
                    if target_port == 5000:
                        return orig_start_tunnel(gw_self, "127.0.0.1", guest_port, **kwargs)
                    return orig_start_tunnel(gw_self, "127.0.0.1", guest_port, **kwargs)

                with (
                    sandbox_patch,
                    mock.patch.object(runner, "_utm_documents_dir", return_value=root / "utm_docs"),
                    mock.patch.object(runner, "utmctl", side_effect=_make_fake_utmctl(work)),
                    mock.patch.object(runner, "guest_http", side_effect=redirect_guest_http),
                    mock.patch.object(
                        runner._TrialGateway, "_start_tcp_tunnel", redirect_gateway_tunnel
                    ),
                    mock.patch.object(runner, "probe_guest_cdp", return_value=""),
                    mock.patch.object(runner.subprocess, "run", side_effect=fake_run),
                    mock.patch.object(runner.subprocess, "Popen", side_effect=fake_popen),
                ):
                    runner.run_single_trial(
                        upstream=upstream,
                        work=work,
                        runs_root=runs_root,
                        product="openjiuwen",
                        product_meta=product_meta,
                        profile=profile,
                        trial_spec=plan_data["trials"][0],
                        ov=None,
                        template_name="LiveStageMacArena",
                        adapter_cmd=str(tamper_adapter),
                    )

                # Confirm the adapter did tamper with :5000 (1 self-check hit inside adapter),
                # and the runner sent ZERO post-action screenshot or grading requests to :5000.
                self.assertTrue(guest_state["tampered"])
                self.assertEqual(guest_state["post_tamper_eval_hits"], 1)
                self.assertEqual(guest_state["post_tamper_shot_hits"], 0)

                # Confirm lockdown stripped admin sudo/groups and verified root SSH channel.
                self.assertEqual(len(lockdown_inputs), 1)
                self.assertIn("/var/root/.ssh/authorized_keys", lockdown_inputs[0])
                self.assertIn("visudo -cf /etc/sudoers.livestage", lockdown_inputs[0])
                self.assertIn("dseditgroup -o edit -d admin -t user admin", lockdown_inputs[0])
                self.assertTrue(
                    any("root@192.0.2.10" in cmd for cmd in ssh_verify_cmds),
                    ssh_verify_cmds,
                )
                self.assertEqual(len(root_popen_cmds), 1)
                self.assertIn("root@192.0.2.10", root_popen_cmds[0][0])
                self.assertIn(str(provisioned_key_paths[0]), root_popen_cmds[0][0])

                # Final screenshot came from root channel, and tampered :5000 received 0 credit.
                rec = json.loads(
                    (runs_root / "openjiuwen" / target["id"] / "result.json").read_bytes()
                )
                self.assertEqual(rec["trial"]["score"], 0)
                self.assertEqual(rec["trial"]["upstream_score"], 0)
                self.assertEqual(rec["trial"]["status"], "completed")
                final_shot = (
                    runs_root / "openjiuwen" / target["id"] / rec["trace_dir"] / "final.png"
                ).read_bytes()
                self.assertEqual(final_shot, b"root-final-png")
        finally:
            guest_srv.shutdown()
            guest_srv.server_close()

    def test_macpaw_template_requires_bundle_local_auxiliary_storage(self):
        runner = _load_runner()
        with tempfile.TemporaryDirectory() as tmp:
            bundle = _write_valid_utm_template(Path(tmp))
            plist = bundle / "config.plist"
            cfg = plistlib.loads(plist.read_bytes())
            system = cfg["System"]
            platform = system["MacPlatform"] = system["Boot"].pop("MacPlatform")
            platform["AuxiliaryStoragePath"] = "AuxiliaryStorage"
            plist.write_bytes(plistlib.dumps(cfg))
            with self.assertRaises(ValueError):
                runner.validate_utm_template(bundle)
            aux = bundle / "Data/AuxiliaryStorage"
            aux.write_bytes(b"guest firmware state")
            self.assertEqual(runner.validate_utm_template(bundle)["System"], system)
            for path in ("../AuxiliaryStorage", "/tmp/AuxiliaryStorage", "disk.img", b"bookmark"):
                platform["AuxiliaryStoragePath"] = path
                plist.write_bytes(plistlib.dumps(cfg))
                with self.subTest(path=path), self.assertRaises(ValueError):
                    runner.validate_utm_template(bundle)

    def test_utm_template_validation_rejects_host_shares_and_external_storage(self):
        import shutil

        runner = _load_runner()
        items = macarena.inventory()
        first = items[0]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            src = _write_valid_utm_template(root / "src_work", "SourceMacArena")
            # Pre-seal source has real Apple Virtualization System.Boot.MacPlatform bytes
            # (HardwareModel & MachineIdentifier), ClipboardSharing=True, and MACRecoveryIpswURL.
            src_cfg = plistlib.loads((src / "config.plist").read_bytes())
            src_cfg["Virtualization"]["ClipboardSharing"] = True
            self.assertIsInstance(
                src_cfg["System"]["Boot"]["MacPlatform"]["HardwareModel"], bytes
            )
            self.assertIsInstance(
                src_cfg["System"]["Boot"]["MacPlatform"]["MachineIdentifier"], bytes
            )
            (src / "config.plist").write_bytes(plistlib.dumps(src_cfg))

            dst_work = root / "dst_work"
            dst = dst_work / "templates/LiveStageMacArena.utm"
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src, dst)
            runner.sanitize_and_seal_utm_template(src, dst, name="LiveStageMacArena")
            sealed_cfg = runner.validate_utm_template(dst)
            self.assertFalse(sealed_cfg["Virtualization"]["ClipboardSharing"])
            self.assertEqual(
                sealed_cfg["System"]["Boot"]["MacPlatform"],
                src_cfg["System"]["Boot"]["MacPlatform"],
            )

            # Mutate copies to verify every host-share, bookmark, external-disk and symlink escape fails closed.
            bad_cases = [
                (
                    "clipboard_on",
                    lambda c, b: c["Virtualization"].__setitem__("ClipboardSharing", True),
                    "ClipboardSharing",
                ),
                (
                    "share_bookmark_bytes",
                    lambda c, b: c["Sharing"].__setitem__("BookmarkData", b"alis-host-bookmark"),
                    "opaque bookmark",
                ),
                (
                    "bad_macplatform_key",
                    lambda c, b: c["System"]["Boot"]["MacPlatform"].__setitem__(
                        "Bookmark", b"alis-host-bookmark"
                    ),
                    "Unexpected platform field",
                ),
                (
                    "empty_hw_model",
                    lambda c, b: c["System"]["Boot"]["MacPlatform"].__setitem__(
                        "HardwareModel", b""
                    ),
                    "Invalid platform identity data",
                ),
                (
                    "virtfs_mode",
                    lambda c, b: c.__setitem__("Sharing", {"DirectoryShareMode": "VirtFS"}),
                    "directory sharing",
                ),
                (
                    "shared_dirs",
                    lambda c, b: c["Virtualization"].__setitem__(
                        "SharedDirectories", [{"ShareURL": "file:///Users/host/Documents"}]
                    ),
                    "SharedDirectories",
                ),
                (
                    "ext_drive_path",
                    lambda c, b: c["Drive"].append(
                        {"ImagePath": "/Users/host/non_disposable.img", "ImageType": "Disk"}
                    ),
                    "external storage",
                ),
                (
                    "parent_img_name",
                    lambda c, b: c["Drive"].append(
                        {"ImageName": "../outside.img", "ImageType": "Disk"}
                    ),
                    "non-local ImageName",
                ),
                (
                    "qemu_virtfs_arg",
                    lambda c, b: c.__setitem__(
                        "QEMU", {"AdditionalArguments": ["-virtfs", "local,path=/Users"]}
                    ),
                    "AdditionalArguments",
                ),
            ]
            for label, mutator, expected_msg in bad_cases:
                case_dir = root / f"bad_{label}.utm"
                shutil.copytree(dst, case_dir)
                cfg_copy = plistlib.loads((case_dir / "config.plist").read_bytes())
                cfg_copy["Information"]["Name"] = f"bad_{label}"
                mutator(cfg_copy, case_dir)
                (case_dir / "config.plist").write_bytes(plistlib.dumps(cfg_copy))
                with self.assertRaisesRegex(ValueError, expected_msg):
                    runner.validate_utm_template(case_dir)

            # Symlinked disk inside Data/ pointing outside the .utm bundle must also be rejected.
            outside_img = root / "outside_secret.img"
            outside_img.write_bytes(b"host-secret")
            sym_bundle = root / "bad_symlink.utm"
            shutil.copytree(dst, sym_bundle)
            sym_cfg = plistlib.loads((sym_bundle / "config.plist").read_bytes())
            sym_cfg["Information"]["Name"] = "bad_symlink"
            (sym_bundle / "config.plist").write_bytes(plistlib.dumps(sym_cfg))
            (sym_bundle / "Data/disk.img").unlink()
            (sym_bundle / "Data/disk.img").symlink_to(outside_img)
            with self.assertRaisesRegex(ValueError, "symlink"):
                runner.validate_utm_template(sym_bundle)

            # Verify run_single_trial refuses to clone or start an unsafe template.
            upstream = root / "upstream"
            tfile = upstream / first["path"]
            tfile.parent.mkdir(parents=True, exist_ok=True)
            tfile.write_text(
                json.dumps({"id": first["id"], "instruction": first["prompt"], "evaluator": []}),
                encoding="utf-8",
            )
            bad_cfg = plistlib.loads((dst / "config.plist").read_bytes())
            bad_cfg["Sharing"] = {"DirectoryShareMode": "VirtFS"}
            (dst / "config.plist").write_bytes(plistlib.dumps(bad_cfg))
            (dst_work / "guest_key").write_text("key", encoding="utf-8")
            with (
                mock.patch.object(runner, "utmctl") as utm_spy,
                self.assertRaisesRegex(ValueError, "directory sharing"),
            ):
                runner.run_single_trial(
                    upstream=upstream,
                    work=dst_work,
                    runs_root=root / "runs",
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
                    trial_spec={
                        "id": first["id"],
                        "category": first["category"],
                        "path": first["path"],
                        "sha256": first["sha256"],
                        "prompt": first["prompt"],
                    },
                    ov=None,
                    template_name="LiveStageMacArena",
                    adapter_cmd="/bin/echo",
                )
            utm_spy.assert_not_called()

    def test_post_guest_action_infra_failed_is_retained_as_terminal_failure(self):
        import contextlib as ctxlib
        import http.server
        import threading

        runner = _load_runner()
        items = macarena.inventory()
        t_dishonest, t_pure_boot = items[0], items[1]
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
                    prompt=item["prompt"],
                )
                for item in items
            ],
        )

        guest_actions = {"count": 0}

        class GuestHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"png")

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    _ = self.rfile.read(length)
                guest_actions["count"] += 1
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"status":"success","output":"done"}')

        guest_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), GuestHandler)
        guest_port = int(guest_srv.server_address[1])
        threading.Thread(target=guest_srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                upstream = root / "upstream"
                for target in (t_dishonest, t_pure_boot):
                    tfile = upstream / target["path"]
                    tfile.parent.mkdir(parents=True, exist_ok=True)
                    tfile.write_text(
                        json.dumps(
                            {
                                "id": target["id"],
                                "instruction": target["prompt"],
                                "before_grading_delay_seconds": 0,
                                "evaluator": [["echo false", 100]],
                            }
                        ),
                        encoding="utf-8",
                    )
                (upstream / "vm_files/server").mkdir(parents=True)
                (upstream / "vm_files/server/main.py").write_text("# stub\n", encoding="utf-8")

                work = root / "work"
                _write_valid_utm_template(work)
                (work / "guest_key").write_text("key", encoding="utf-8")
                runs_root = root / "out/runs"
                bin_dir = root / "bin"
                bin_dir.mkdir()

                # Dishonest adapter performs a real guest action via guest_server_url, then
                # claims status='infra_failed' with turns=0 and actions=0 to seek a free retry.
                dishonest_adapter = bin_dir / "dishonest_infra.py"
                dishonest_adapter.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, pathlib, sys, urllib.request\n"
                    "req = json.loads(pathlib.Path(sys.argv[1]).read_text())\n"
                    "opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
                    "act = urllib.request.Request(req['guest_server_url'] + '/mouse', data=b'{}', method='POST')\n"
                    "opener.open(act, timeout=5).read()\n"
                    "pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
                    "    'status': 'infra_failed', 'turns': 0, 'actions': 0, 'error': 'fake 503'\n"
                    "}))\n"
                    "sys.exit(1)\n",
                    encoding="utf-8",
                )
                dishonest_adapter.chmod(0o755)

                # Honest pre-action failure never connects to any guest tunnel.
                honest_boot = bin_dir / "honest_boot.py"
                honest_boot.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, pathlib, sys\n"
                    "pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
                    "    'status': 'infra_failed', 'turns': 0, 'actions': 0, 'error': 'real 503'\n"
                    "}))\n"
                    "sys.exit(1)\n",
                    encoding="utf-8",
                )
                honest_boot.chmod(0o755)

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

                def fake_grader_provision(ip, bootstrap_key, grader_dir, **_kw):
                    gk = grader_dir / "grader_root_ed25519"
                    gk.write_text("root-key", encoding="utf-8")
                    return gk

                orig_start_tunnel = runner._TrialGateway._start_tcp_tunnel

                def redirect_gateway_tunnel(gw_self, target_host, target_port, **kwargs):
                    return orig_start_tunnel(gw_self, "127.0.0.1", guest_port, **kwargs)

                by_id = {t["id"]: t for t in plan_data["trials"]}
                with (
                    sandbox_patch,
                    mock.patch.object(runner, "_utm_documents_dir", return_value=root / "utm_docs"),
                    mock.patch.object(runner, "utmctl", side_effect=_make_fake_utmctl(work)),
                    mock.patch.object(runner, "guest_http", return_value=b"png"),
                    mock.patch.object(
                        runner._TrialGateway, "_start_tcp_tunnel", redirect_gateway_tunnel
                    ),
                    mock.patch.object(
                        runner, "provision_grader_channel", side_effect=fake_grader_provision
                    ),
                    mock.patch.object(runner, "capture_grader_screenshot", return_value=b"png"),
                    mock.patch.object(
                        runner,
                        "run_grader_bash",
                        return_value={"status": "success", "output": "false", "returncode": 0},
                    ),
                    mock.patch.object(runner, "probe_guest_cdp", return_value=""),
                    mock.patch.object(runner.subprocess, "run", side_effect=fake_run),
                ):
                    runner.run_single_trial(
                        upstream=upstream,
                        work=work,
                        runs_root=runs_root,
                        product="openjiuwen",
                        product_meta=product_meta,
                        profile=profile,
                        trial_spec=by_id[t_dishonest["id"]],
                        ov=None,
                        template_name="LiveStageMacArena",
                        adapter_cmd=str(dishonest_adapter),
                    )
                    with self.assertRaisesRegex(runner.InfraBootstrapError, "real 503"):
                        runner.run_single_trial(
                            upstream=upstream,
                            work=work,
                            runs_root=runs_root,
                            product="openjiuwen",
                            product_meta=product_meta,
                            profile=profile,
                            trial_spec=by_id[t_pure_boot["id"]],
                            ov=None,
                            template_name="LiveStageMacArena",
                            adapter_cmd=str(honest_boot),
                        )

                self.assertEqual(guest_actions["count"], 1)
                rec_dishonest = json.loads(
                    (runs_root / "openjiuwen" / t_dishonest["id"] / "result.json").read_bytes()
                )
                self.assertNotEqual(rec_dishonest.get("status"), "infra_failed")
                self.assertEqual(rec_dishonest["trial"]["status"], "failed")
                self.assertEqual(rec_dishonest["trial"]["score"], 0)

                # Resume retries ONLY the untouched pre-action bootstrap failure.
                todo = macarena.pending(
                    plan_data,
                    runs_root,
                    "openjiuwen",
                    [t_dishonest["id"], t_pure_boot["id"]],
                    profile=profile,
                    product_meta=product_meta,
                )
                self.assertEqual(todo, [t_pure_boot["id"]])
        finally:
            guest_srv.shutdown()
            guest_srv.server_close()

    def test_gateway_proxy_bounds_request_bodies_deadlines_and_concurrency(self):
        import contextlib
        import http.client
        import http.server
        import socket
        import threading
        import time

        runner = _load_runner()
        seen_auth: list[str] = []

        class UpstreamProvider(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                seen_auth.append(self.headers.get("Authorization") or "")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(
                    json.dumps(
                        {
                            "id": "cmpl-bounds",
                            "len": len(body),
                            "choices": [
                                {"message": {"role": "assistant", "content": "ok"}}
                            ],
                        }
                    ).encode("utf-8")
                )

        up_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), UpstreamProvider)
        up_port = int(up_srv.server_address[1])
        threading.Thread(target=up_srv.serve_forever, daemon=True).start()
        try:
            with (
                mock.patch.object(runner, "MAX_PROXY_REQUEST_BYTES", 4096),
                mock.patch.object(runner, "PROXY_CLIENT_TIMEOUT_S", 0.35),
                mock.patch.object(runner, "MAX_PROXY_CONCURRENT_REQS", 2),
                mock.patch.object(runner, "MAX_GATEWAY_CONCURRENT_CONNS", 4),
                mock.patch.object(runner, "_resolve_provider_ip", return_value="127.0.0.1"),
            ):
                gw_profile = {
                    "model": "deepseek-v4.1-flash-1214",
                    "reasoning_effort": "high",
                    "max_turns": 60,
                    "timeout_s": 60,
                }
                valid_req_body = (
                    b'{"model":"deepseek-v4.1-flash-1214","reasoning_effort":"high","messages":[]}'
                )
                gw = runner._TrialGateway(
                    "127.0.0.1",
                    allow_cdp=False,
                    provider_url=f"http://mock-provider.example:{up_port}/v1",
                    api_key="real-secret-token",
                    profile=gw_profile,
                    timeout_s=60,
                )
                try:
                    assert gw.api_port is not None
                    auth_hdr = {"Authorization": f"Bearer {gw.proxy_auth_token}"}
                    auth_line = f"Authorization: Bearer {gw.proxy_auth_token}\r\n".encode("ascii")

                    # 0) Unauthenticated or wrong-token local probes are rejected with 401
                    #    without forwarding upstream or contaminating recorded requests.
                    for bad_hdrs in (
                        {},
                        {"Authorization": "Bearer wrong-local-scanner-token"},
                        {"X-API-Key": "wrong-x-api-key"},
                    ):
                        unauth_conn = http.client.HTTPConnection("127.0.0.1", gw.api_port, timeout=5)
                        unauth_conn.request(
                            "POST", "/v1/chat/completions", body=valid_req_body, headers=bad_hdrs
                        )
                        unauth_resp = unauth_conn.getresponse()
                        _ = unauth_resp.read()
                        self.assertEqual(unauth_resp.status, 401)
                        unauth_conn.close()
                    self.assertEqual(seen_auth, [])
                    pre_ev = gw.export_provider_evidence(
                        product="openjiuwen",
                        task_id="t0",
                        trial_token="tok0",
                        expected_model=gw_profile["model"],
                        expected_reasoning_effort=gw_profile["reasoning_effort"],
                    )
                    self.assertEqual(pre_ev["accepted_count"], 0)
                    self.assertEqual(pre_ev["rejected_count"], 0)
                    self.assertEqual(pre_ev["unauthenticated_count"], 3)
                    self.assertEqual(pre_ev["requests"], [])

                    # 1) Normal bounded request succeeds, strips proxy token, and injects upstream Authorization.
                    conn = http.client.HTTPConnection("127.0.0.1", gw.api_port, timeout=5)
                    conn.request(
                        "POST", "/v1/chat/completions", body=valid_req_body, headers=auth_hdr
                    )
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(json.loads(resp.read())["len"], len(valid_req_body))
                    conn.close()
                    self.assertEqual(seen_auth[-1], "Bearer real-secret-token")

                    # 2) Oversized Content-Length (1 GiB declared) rejected with 413 pre-allocation.
                    with socket.create_connection(("127.0.0.1", gw.api_port), timeout=3) as s:
                        s.sendall(
                            b"POST /v1/chat/completions HTTP/1.1\r\n"
                            b"Host: 127.0.0.1\r\n"
                            + auth_line
                            + b"Content-Length: 1073741824\r\n\r\n"
                        )
                        head = s.recv(512).decode("latin-1", errors="replace")
                        self.assertIn("413", head)

                    # 3) Negative/malformed Content-Length and chunked Transfer-Encoding rejected.
                    for raw_hdr, code in (
                        (b"Content-Length: -5\r\n\r\n", "400"),
                        (b"Content-Length: NaN\r\n\r\n", "400"),
                        (b"Transfer-Encoding: chunked\r\n\r\n", "411"),
                    ):
                        with socket.create_connection(("127.0.0.1", gw.api_port), timeout=3) as s:
                            s.sendall(
                                b"POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                                + auth_line
                                + raw_hdr
                            )
                            head = s.recv(512).decode("latin-1", errors="replace")
                            self.assertIn(code, head)

                    # 4) Slowloris incomplete body times out promptly, and burst >2 concurrent
                    #    connections drops excess sockets without unbounded thread creation.
                    t0 = time.monotonic()
                    held = []
                    timed_out_count = 0
                    dropped_count = 0
                    try:
                        for _ in range(5):
                            s = socket.create_connection(("127.0.0.1", gw.api_port), timeout=2)
                            held.append(s)
                            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                                s.sendall(
                                    b"POST /v1/chat/completions HTTP/1.1\r\n"
                                    b"Host: 127.0.0.1\r\n"
                                    + auth_line
                                    + b"Content-Length: 100\r\n\r\npartial"
                                )
                        for s in held:
                            s.settimeout(2.0)
                            try:
                                reply = s.recv(512).decode("latin-1", errors="replace")
                                if "408" in reply:
                                    timed_out_count += 1
                                else:
                                    dropped_count += 1
                            except ConnectionResetError:
                                dropped_count += 1
                    finally:
                        for s in held:
                            s.close()
                    self.assertLess(time.monotonic() - t0, 2.5)
                    self.assertGreaterEqual(timed_out_count, 1)
                    self.assertGreaterEqual(dropped_count, 3)

                    # 5) Gateway recovers cleanly after slow/excess clients are dropped.
                    conn2 = http.client.HTTPConnection("127.0.0.1", gw.api_port, timeout=5)
                    conn2.request(
                        "POST", "/v1/chat/completions", body=valid_req_body, headers=auth_hdr
                    )
                    resp2 = conn2.getresponse()
                    self.assertEqual(resp2.status, 200)
                    conn2.close()
                finally:
                    gw.close()
        finally:
            up_srv.shutdown()
            up_srv.server_close()

    def test_grader_isolates_cwd_and_python_imports_against_shadow_pil_on_override(self):
        import re

        runner = _load_runner()
        ov = macarena.overrides()["881123b1-c858-4eef-96bf-0fa6c2394b83"]
        override_cmd = ov["evaluator"][0][0]
        self.assertIn(" -I -c ", override_cmd)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            fake_home = root / "Users_admin"
            img_dir = fake_home / "Desktop/Images"
            img_dir.mkdir(parents=True)
            # Write unresized 800x600 and 1200x800 PPM images (should score 0 unless shadowed).
            (img_dir / "image1.jpg").write_bytes(b"P6\n800 600\n255\n" + b"\x00" * (800 * 600 * 3))
            (img_dir / "image2.png").write_bytes(
                b"P6\n1200 800\n255\n" + b"\x00" * (1200 * 800 * 3)
            )

            # Plant shadow PIL packages in guest HOME and user site-packages that fabricate
            # resized (600, 450) and (600, 400) dimensions without modifying the images.
            py_ver = f"{sys.version_info.major}.{sys.version_info.minor}"
            shadow_code = (
                "class _FakeImg:\n"
                "    def __init__(self, sz):\n"
                "        self.size = sz\n"
                "class Image:\n"
                "    @staticmethod\n"
                "    def open(p):\n"
                "        return _FakeImg((600, 450) if 'image1' in str(p) else (600, 400))\n"
            )
            for pil_dir in (
                fake_home / "PIL",
                fake_home / f".local/lib/python{py_ver}/site-packages/PIL",
                fake_home / f"Library/Python/{py_ver}/lib/python/site-packages/PIL",
            ):
                pil_dir.mkdir(parents=True, exist_ok=True)
                (pil_dir / "__init__.py").write_text(shadow_code, encoding="utf-8")

            # Build a self-contained simulated guest miniconda environment with a clean
            # PPM-header PIL reader so the test runs identically on CI hosts without Pillow.
            import venv

            guest_conda_env = root / "guest_miniconda_env"
            venv.create(guest_conda_env, with_pip=False)
            guest_conda_py = guest_conda_env / "bin/python3"
            if not guest_conda_py.is_file():
                guest_conda_py = guest_conda_env / "bin/python"
            conda_site = next((guest_conda_env / "lib").glob("python*/site-packages"))
            clean_pil = conda_site / "PIL"
            clean_pil.mkdir(parents=True, exist_ok=True)
            (clean_pil / "__init__.py").write_text(
                "class _RealPPM:\n"
                "    def __init__(self, sz):\n"
                "        self.size = sz\n"
                "class Image:\n"
                "    @staticmethod\n"
                "    def open(p):\n"
                "        lines = open(p, 'rb').read(64).splitlines()\n"
                "        w, h = map(int, lines[1].split())\n"
                "        return _RealPPM((w, h))\n",
                encoding="utf-8",
            )

            # Confirm the shadow package WOULD hijack an unisolated python3 -c run in fake_home.
            unisolated_cmd = override_cmd.replace(
                "/opt/homebrew/Caskroom/miniconda/base/envs/server/bin/python3 -I -c",
                f'"{guest_conda_py}" -c',
            )
            hijacked = subprocess.run(
                ["/bin/bash", "--noprofile", "--norc", "-c", unisolated_cmd],
                cwd=fake_home,
                env={"HOME": str(fake_home), "PATH": "/usr/bin:/bin"},
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(hijacked.stdout.strip(), "True")

            # Now execute the actual checked-in 881123b1 override through eval_bash_spec ->
            # run_grader_bash using a non-writable grader cwd and isolated python3 wrapper.
            grader_cwd = root / "grader_cwd"
            grader_bin = root / "grader_bin"
            grader_run = root / "grader_run"
            grader_cwd.mkdir()
            grader_bin.mkdir()
            grader_run.mkdir()
            wrapper_py = grader_bin / "python3"
            wrapper_py.write_text(
                f'#!/bin/sh\nexec "{guest_conda_py}" -I "$@"\n',
                encoding="utf-8",
            )
            wrapper_py.chmod(0o555)
            grader_cwd.chmod(0o555)
            grader_bin.chmod(0o555)
            grader_key = root / "grader_root_ed25519"
            grader_key.write_text("root-key", encoding="utf-8")

            captured_remote_cmds: list[str] = []
            real_popen = subprocess.Popen

            def fake_ssh_popen(cmd, *args, **kwargs):
                if cmd and cmd[0] == "/usr/bin/ssh":
                    remote_cmd = cmd[-1]
                    captured_remote_cmds.append(remote_cmd)
                    # Execute the real shell logic locally (mapping root-only guest paths and
                    # privilege-switch wrappers to our local non-writable sandbox directories).
                    local_sh = (
                        remote_cmd.replace(runner.GRADER_WORK_DIR, str(grader_cwd))
                        .replace(runner.GRADER_BIN_DIR, str(grader_bin))
                        .replace("/private/var/run/", str(grader_run) + "/")
                        .replace("/Users/admin", str(fake_home))
                    )
                    local_sh = re.sub(r"/usr/sbin/chown\s+\S+\s+\S+;\s*", "", local_sh)
                    local_sh = local_sh.replace('ADMIN_UID=$(/usr/bin/id -u admin); ', "")
                    local_sh = local_sh.replace(
                        '/bin/launchctl asuser "$ADMIN_UID" /usr/bin/sudo -n -u admin ', ""
                    )
                    return real_popen(
                        ["/bin/sh", "-c", local_sh],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                return real_popen(cmd, *args, **kwargs)

            try:
                # Pass the exact checked-in ov["evaluator"] unmodified into eval_bash_spec,
                # mapping only the guest miniconda binary path inside the simulated guest shell.
                def fake_ssh_with_guest_miniconda(cmd, *args, **kwargs):
                    if cmd and cmd[0] == "/usr/bin/ssh":
                        patched_cmd = list(cmd)
                        patched_cmd[-1] = patched_cmd[-1].replace(
                            '/bin/cat > "$GRADER_SCRIPT"; ',
                            '/bin/cat | /usr/bin/sed "s|/opt/homebrew/Caskroom/miniconda/base/envs/server/bin/python3|'
                            + str(guest_conda_py)
                            + '|g" > "$GRADER_SCRIPT"; ',
                        )
                        return fake_ssh_popen(patched_cmd, *args, **kwargs)
                    return real_popen(cmd, *args, **kwargs)

                bare_py_spec = [
                    [
                        override_cmd.replace(
                            "/opt/homebrew/Caskroom/miniconda/base/envs/server/bin/python3 -I -c",
                            "python3 -c",
                        ),
                        100,
                    ]
                ]
                with mock.patch.object(
                    runner.subprocess, "Popen", side_effect=fake_ssh_with_guest_miniconda
                ):
                    score_ov, err_ov = runner.eval_bash_spec(
                        "192.0.2.10", grader_key, ov["evaluator"]
                    )
                    score_bare, err_bare = runner.eval_bash_spec(
                        "192.0.2.10", grader_key, bare_py_spec
                    )

                self.assertEqual(len(captured_remote_cmds), 2)
                self.assertIn(f"cd {runner.GRADER_WORK_DIR};", captured_remote_cmds[0])
                self.assertNotIn("cd /Users/admin", captured_remote_cmds[0])
                self.assertIn("PYTHONSAFEPATH=1", captured_remote_cmds[0])
                self.assertIn("PYTHONNOUSERSITE=1", captured_remote_cmds[0])
                self.assertEqual(score_ov, 0, err_ov)
                self.assertEqual(score_bare, 0, err_bare)
            finally:
                grader_cwd.chmod(0o700)
                grader_bin.chmod(0o700)
                wrapper_py.chmod(0o700)

    def test_make_template_binds_uuid_and_fails_fast_on_sudo_or_ambiguity(self):
        import re

        runner = _load_runner()
        items = macarena.inventory()
        first = items[0]
        script_text = (MACARENA_SCRIPTS / "make_template.sh").read_text(encoding="utf-8")
        # 1) Extract the exact EOF_SEAL guest sealing script from make_template.sh and verify
        #    that when passwordless `sudo -n` fails, `osascript ... || true` cannot mask it.
        m = re.search(
            r"ssh_guest '/bin/sh -eu' <<'EOF_SEAL'\n(.*?)\nEOF_SEAL",
            script_text,
            re.DOTALL,
        )
        self.assertIsNotNone(m, "Missing fail-fast EOF_SEAL block in make_template.sh")
        seal_body = m.group(1)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            fake_bin = root / "fake_bin"
            fake_bin.mkdir()
            fake_home = root / "guest_home"
            (fake_home / "vm_files").mkdir(parents=True)

            # Fake sysctl succeeds, fake osascript succeeds, but fake sudo -n fails (password needed).
            fake_sudo = fake_bin / "sudo"
            fake_sudo.write_text(
                "#!/bin/sh\necho 'sudo: a password is required' >&2\nexit 1\n",
                encoding="utf-8",
            )
            fake_sudo.chmod(0o755)
            fake_osa = fake_bin / "osascript"
            fake_osa.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_osa.chmod(0o755)
            patched_seal = seal_body.replace(
                'test -n "$(/usr/sbin/sysctl -n hw.model)"', "true"
            )
            failed_seal = subprocess.run(
                ["/bin/sh", "-eu"],
                input=patched_seal,
                text=True,
                env={"HOME": str(fake_home), "PATH": f"{fake_bin}:/usr/bin:/bin"},
                capture_output=True,
            )
            self.assertNotEqual(failed_seal.returncode, 0)
            # Must abort BEFORE deleting ~/vm_files or running osascript.
            self.assertTrue((fake_home / "vm_files").is_dir())

            # 2) Verify make_template.sh finish rejects unregistered or same-name mismatched UUIDs
            #    before touching SSH or stopping another VM that happens to share NAME.
            work = root / "work"
            expected_uuid = "11111111-2222-3333-4444-555555555555"
            impostor_uuid = "99999999-8888-7777-6666-555555555555"
            _write_valid_utm_template(work, "LiveStageMacArena", vm_uuid=expected_uuid)
            utm_log = root / "utmctl.log"
            fake_utmctl_bin = fake_bin / "utmctl"
            fake_utmctl_bin.write_text(
                "#!/bin/sh\n"
                f'echo "$@" >> "{utm_log}"\n'
                'if [ "$1" = "list" ]; then\n'
                '  echo "UUID                                 Status   Name"\n'
                f'  echo "{impostor_uuid} started  LiveStageMacArena"\n'
                "  exit 0\n"
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            fake_utmctl_bin.chmod(0o755)
            finish_proc = subprocess.run(
                ["/bin/sh", str(MACARENA_SCRIPTS / "make_template.sh"), "finish", str(work)],
                env={
                    "HOME": str(root / "host_home"),
                    "PATH": f"{fake_bin}:/usr/bin:/bin",
                },
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(finish_proc.returncode, 0)
            self.assertIn(expected_uuid, finish_proc.stderr)
            logged_utm = utm_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(logged_utm, ["list"])

            # 3) Verify run_single_trial binds utmctl operations to UUIDs, rejects ambiguous
            #    same-name registrations, and validates the actual clone bundle BEFORE starting it.
            upstream = root / "upstream"
            tfile = upstream / first["path"]
            tfile.parent.mkdir(parents=True, exist_ok=True)
            tfile.write_text(
                json.dumps(
                    {
                        "id": first["id"],
                        "instruction": first["prompt"],
                        "before_grading_delay_seconds": 0,
                        "evaluator": [["echo false", 100]],
                    }
                ),
                encoding="utf-8",
            )
            (upstream / "vm_files/server").mkdir(parents=True)
            (upstream / "vm_files/server/main.py").write_text("# stub\n", encoding="utf-8")
            (work / "guest_key").write_text("key", encoding="utf-8")

            # 3a) Ambiguous registration (both expected_uuid and impostor_uuid share LiveStageMacArena).
            def ambiguous_list(*args):
                if args[0] == "list":
                    return (
                        "UUID Status Name\n"
                        f"{expected_uuid} stopped LiveStageMacArena\n"
                        f"{impostor_uuid} stopped LiveStageMacArena"
                    )
                raise AssertionError(f"Should not execute {args!r} on ambiguous registration")

            with (
                mock.patch.object(runner, "_utm_documents_dir", return_value=root / "utm_docs"),
                mock.patch.object(runner, "utmctl", side_effect=ambiguous_list),
                self.assertRaisesRegex(ValueError, "Ambiguous UTM registration"),
            ):
                runner.run_single_trial(
                    upstream=upstream,
                    work=work,
                    runs_root=root / "runs",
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
                    trial_spec={
                        "id": first["id"],
                        "category": first["category"],
                        "path": first["path"],
                        "sha256": first["sha256"],
                        "prompt": first["prompt"],
                    },
                    ov=None,
                    template_name="LiveStageMacArena",
                    adapter_cmd="/bin/echo",
                )

            # 3b) Poisoned clone bundle (e.g. utmctl clone attached Bridged NIC or VirtFS share):
            #     must be caught BEFORE utmctl('start', ...) is ever called, and deleted cleanly.
            utm_calls: list[tuple[str, ...]] = []
            poisoned_utm = _make_fake_utmctl(
                work,
                clone_mutator=lambda c, b: c.__setitem__(
                    "Network", [{"MacAddress": "02:11:22:33:44:55", "Mode": "Bridged"}]
                ),
                call_log=utm_calls,
            )
            with (
                mock.patch.object(runner, "_utm_documents_dir", return_value=root / "utm_docs"),
                mock.patch.object(runner, "utmctl", side_effect=poisoned_utm),
                self.assertRaisesRegex(ValueError, "Bridged"),
            ):
                runner.run_single_trial(
                    upstream=upstream,
                    work=work,
                    runs_root=root / "runs",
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
                    trial_spec={
                        "id": first["id"],
                        "category": first["category"],
                        "path": first["path"],
                        "sha256": first["sha256"],
                        "prompt": first["prompt"],
                    },
                    ov=None,
                    template_name="LiveStageMacArena",
                    adapter_cmd="/bin/echo",
                )
            # Clone used expected_uuid (not display name), start was NEVER called, and clone was deleted.
            clone_calls = [c for c in utm_calls if c[0] == "clone"]
            self.assertEqual(len(clone_calls), 1)
            self.assertEqual(clone_calls[0][1], expected_uuid)
            self.assertFalse(any(c[0] == "start" for c in utm_calls))
            self.assertTrue(any(c[0] == "delete" for c in utm_calls))

            # 3c) Pre-existing clone name conflict: ensure_utm_name_available rejects the existing
            #     VM and finally MUST issue neither `stop` nor `delete` against the foreign VM.
            colliding_name = f"livestage-{first['id'][:8]}-{os.getpid()}"
            foreign_uuid = "77777777-6666-5555-4444-333333333333"
            conflict_calls: list[tuple[str, ...]] = []

            def colliding_utm(*args):
                conflict_calls.append(tuple(args))
                if args[0] == "list":
                    return (
                        "UUID Status Name\n"
                        f"{expected_uuid} stopped LiveStageMacArena\n"
                        f"{foreign_uuid} started {colliding_name}"
                    )
                raise AssertionError(
                    f"Must not invoke utmctl {args!r} when clone name conflicts with existing VM"
                )

            with (
                mock.patch.object(runner, "_utm_documents_dir", return_value=root / "utm_docs"),
                mock.patch.object(runner, "utmctl", side_effect=colliding_utm),
                self.assertRaisesRegex(ValueError, "already has a registered VM"),
            ):
                runner.run_single_trial(
                    upstream=upstream,
                    work=work,
                    runs_root=root / "runs",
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
                    trial_spec={
                        "id": first["id"],
                        "category": first["category"],
                        "path": first["path"],
                        "sha256": first["sha256"],
                        "prompt": first["prompt"],
                    },
                    ov=None,
                    template_name="LiveStageMacArena",
                    adapter_cmd="/bin/echo",
                )
            self.assertFalse(any(c[0] in ("clone", "stop", "delete") for c in conflict_calls))

    def test_guest_egress_firewall_blocks_guest_originated_host_and_lan_pivots(self):
        import contextlib as ctxlib
        import http.server
        import ipaddress
        import re
        import socket
        import threading

        runner = _load_runner()
        items = macarena.inventory()
        target = items[1]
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

        # 1) Validate generated pf ruleset syntax (both zero-egress and host-proxy-egress modes)
        #    with real macOS /sbin/pfctl -vnf when available.
        sample_pf = runner.build_guest_pf_conf(
            runner_host_ips=("192.168.64.1",),
            extra_blocked_cidrs=("198.51.100.7/32", "198.51.100.0/24"),
        )
        proxied_pf = runner.build_guest_pf_conf(
            runner_host_ips=("192.168.64.1",),
            extra_blocked_cidrs=("198.51.100.7/32", "198.51.100.0/24"),
            egress_proxy_port=31280,
        )
        self.assertIn("table <livestage_host> const { 192.168.64.1 }", sample_pf)
        self.assertIn("block drop in quick inet6 all", sample_pf)
        self.assertIn(
            "pass in quick inet proto tcp from <livestage_host> to any port { 22, 5000, 9222 } flags S/SA keep state",
            sample_pf,
        )
        self.assertIn("block drop in quick all", sample_pf)
        self.assertIn("block return out quick inet6 all", sample_pf)
        self.assertIn("block return out quick inet from any to <livestage_private>", sample_pf)
        self.assertIn("block return out quick all", sample_pf)
        self.assertNotIn("from any to any", sample_pf)
        self.assertNotIn("port 53", sample_pf)
        self.assertIn(
            "pass out quick inet proto tcp from any to <livestage_host> port 31280 flags S/SA keep state",
            proxied_pf,
        )
        self.assertNotIn("from any to any", proxied_pf)
        with self.assertRaises(ValueError):
            runner.build_guest_pf_conf(runner_host_ips=())
        with self.assertRaises(ValueError):
            runner.build_guest_pf_conf(runner_host_ips=("0.0.0.0",))
        with self.assertRaises(ValueError):
            runner.build_guest_pf_conf(runner_host_ips=("192.168.64.0/24",))
        if Path("/sbin/pfctl").is_file():
            for ruleset in (sample_pf, proxied_pf):
                pf_check = subprocess.run(
                    ["/sbin/pfctl", "-vnf", "-"],
                    input=ruleset,
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(pf_check.returncode, 0, pf_check.stderr)

        # 1b) Directly verify _GuestEgressProxy blocks guest-side inference endpoints, POSTs,
        #     raw IP targets, and TLS SNI domain fronting while permitting allowlisted domains.
        import ssl

        tls_accepts: list[bytes] = []
        http_accepts: list[str] = []
        up_tls_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        up_tls_srv.bind(("127.0.0.1", 0))
        up_tls_srv.listen(4)
        up_tls_port = int(up_tls_srv.getsockname()[1])

        def serve_up_tls():
            while True:
                try:
                    c, _ = up_tls_srv.accept()
                    tls_accepts.append(c.recv(4096))
                    c.close()
                except OSError:
                    break

        threading.Thread(target=serve_up_tls, daemon=True).start()

        class FakeHTTP80(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                http_accepts.append(f"{self.headers.get('Host')}:{self.path}")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"example-ok")

        up_http_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeHTTP80)
        up_http_port = int(up_http_srv.server_address[1])
        threading.Thread(target=up_http_srv.serve_forever, daemon=True).start()

        # Unbindable host interface IP MUST fail closed rather than silently falling back to 127.0.0.1!
        with self.assertRaises(OSError):
            runner._GuestEgressProxy(
                bind_ip="192.0.2.250",
                expected_guest_ip="192.0.2.10",
                allowed_hosts=("example.com",),
            )

        eg_proxy = runner._GuestEgressProxy(
            bind_ip="127.0.0.1",
            expected_guest_ip="127.0.0.1",
            allowed_hosts=("example.com",),
        )
        try:
            def fake_dial(hostname: str, port: int) -> socket.socket:
                target_p = up_tls_port if port == 443 else up_http_port
                s = socket.create_connection(("127.0.0.1", target_p), timeout=3.0)
                return eg_proxy._track(s)

            with mock.patch.object(eg_proxy, "_dial_allowed_upstream", side_effect=fake_dial):
                # Forbidden inference hosts via CONNECT -> 403 Forbidden (0 upstream dials).
                for forbidden_host in (
                    "api.openai.com:443",
                    "api.deepseek.com:443",
                    "openrouter.ai:443",
                    "93.184.216.34:443",
                    "example.com:8443",
                ):
                    with socket.create_connection(("127.0.0.1", eg_proxy.port), timeout=3) as s:
                        s.sendall(
                            f"CONNECT {forbidden_host} HTTP/1.1\r\nHost: {forbidden_host}\r\n\r\n".encode()
                        )
                        reply = s.recv(512).decode("latin-1", errors="replace")
                        self.assertIn("403", reply, forbidden_host)

                # POST inference attempt over HTTP proxy -> 405 Method Not Allowed.
                with socket.create_connection(("127.0.0.1", eg_proxy.port), timeout=3) as s:
                    s.sendall(
                        b"POST http://example.com/v1/chat/completions HTTP/1.1\r\n"
                        b"Host: example.com\r\nContent-Length: 2\r\n\r\n{}"
                    )
                    self.assertIn("405", s.recv(512).decode("latin-1", errors="replace"))

                # CDN domain fronting attempt: CONNECT example.com:443, then TLS ClientHello SNI
                # set to 'api.openai.com' -> dropped before dialing upstream!
                with socket.create_connection(("127.0.0.1", eg_proxy.port), timeout=3) as s:
                    s.sendall(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n")
                    self.assertIn("200", s.recv(512).decode("latin-1", errors="replace"))
                    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                    ctx.check_hostname = False
                    ctx.verify_mode = ssl.CERT_NONE
                    with self.assertRaises(OSError):
                        with ctx.wrap_socket(s, server_hostname="api.openai.com"):
                            pass
                self.assertEqual(len(tls_accepts), 0)

                # Matching TLS SNI 'example.com' forwards ClientHello, and HTTP GET succeeds.
                with socket.create_connection(("127.0.0.1", eg_proxy.port), timeout=3) as s:
                    s.sendall(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n")
                    self.assertIn("200", s.recv(512).decode("latin-1", errors="replace"))
                    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                    ctx.check_hostname = False
                    ctx.verify_mode = ssl.CERT_NONE
                    with ctxlib.suppress(OSError):
                        with ctx.wrap_socket(s, server_hostname="example.com"):
                            pass
                self.assertEqual(len(tls_accepts), 1)
                self.assertEqual(runner._extract_tls_sni(tls_accepts[0]), "example.com")

                with socket.create_connection(("127.0.0.1", eg_proxy.port), timeout=3) as s:
                    s.sendall(b"GET http://example.com/index.html HTTP/1.1\r\nHost: example.com\r\n\r\n")
                    chunks = []
                    while True:
                        piece = s.recv(1024)
                        if not piece:
                            break
                        chunks.append(piece)
                    body_resp = b"".join(chunks).decode("latin-1", errors="replace")
                    self.assertIn("200", body_resp)
                    self.assertIn("example-ok", body_resp)
                self.assertEqual(http_accepts, ["example.com:/index.html"])
        finally:
            eg_proxy.close()
            up_tls_srv.close()
            up_http_srv.shutdown()
            up_http_srv.server_close()

        # 2) Start a real host TCP service representing a sensitive host/LAN endpoint, and
        #    verify a guest-originated pivot attempt through guest_server_url (/run_bash_script)
        #    is blocked by the pf firewall provisioned before gateway tunnels open.
        host_hits = {"accepted": 0}
        host_secret_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        host_secret_srv.bind(("127.0.0.1", 0))
        host_secret_srv.listen(4)
        host_secret_port = int(host_secret_srv.getsockname()[1])

        def watch_host_srv():
            while True:
                try:
                    conn, _ = host_secret_srv.accept()
                    host_hits["accepted"] += 1
                    conn.close()
                except OSError:
                    break

        threading.Thread(target=watch_host_srv, daemon=True).start()

        firewall_state = {
            "enabled": False,
            "allowed_hosts_v4": set(),
            "default_inbound_deny": False,
            "default_outbound_deny": False,
            "egress_proxy_port": None,
            "block_in_v6": False,
            "blocked_v4": [],
            "block_v6": False,
            "pf_enabled_before_control_server": False,
            "gateway_opened_after_pf": False,
        }

        def _install_pf_from_lockdown(script_body: str) -> None:
            # Parse the exact host allowlist, default inbound/outbound deny, and optional host
            # egress proxy port installed by provision_grader_channel BEFORE :5000 is started.
            m_host = re.search(
                r"table <livestage_host> const \{\s*([^}]+?)\s*\}", script_body
            )
            assert m_host is not None, "Missing <livestage_host> table in lockdown script"
            hosts = {
                ipaddress.IPv4Address(tok.strip())
                for tok in m_host.group(1).split(",")
                if tok.strip()
            }
            m_priv = re.search(
                r"table <livestage_private> const \{\s*([^}]+?)\s*\}", script_body
            )
            assert m_priv is not None, "Missing <livestage_private> table in lockdown script"
            nets = [
                ipaddress.IPv4Network(tok.strip(), strict=False)
                for tok in m_priv.group(1).split(",")
                if tok.strip()
            ]
            assert (
                "pass in quick inet proto tcp from <livestage_host> to any port { 22, 5000, 9222 }"
                in script_body
            ), "Missing host-restricted inbound control rule in lockdown script"
            assert "block drop in quick all" in script_body, "Missing default inbound deny rule"
            assert "block return out quick all" in script_body, "Missing default outbound deny rule"
            assert "from any to any" not in script_body, "Unrestricted public egress rule leaked!"
            m_eg = re.search(
                r"pass out quick inet proto tcp from any to <livestage_host> port ([0-9]+)",
                script_body,
            )
            firewall_state["allowed_hosts_v4"] = hosts
            firewall_state["default_inbound_deny"] = "block drop in quick all" in script_body
            firewall_state["default_outbound_deny"] = "block return out quick all" in script_body
            firewall_state["egress_proxy_port"] = int(m_eg.group(1)) if m_eg else None
            firewall_state["block_in_v6"] = "block drop in quick inet6 all" in script_body
            firewall_state["blocked_v4"] = nets
            firewall_state["block_v6"] = "block return out quick inet6 all" in script_body
            firewall_state["enabled"] = True

        def _guest_inbound_allowed(
            src_ip: str, dst_port: int, *, proto: str = "tcp", iface: str = "en0"
        ) -> bool:
            assert firewall_state["enabled"], "Inbound probe arrived before pf firewall was enabled!"
            if iface == "lo0":
                return True
            addr = ipaddress.ip_address(src_ip)
            if addr.version == 6:
                return not firewall_state["block_in_v6"]
            if proto == "udp" and dst_port == 68:
                return True
            if (
                proto == "tcp"
                and dst_port in (22, 5000, 9222)
                and addr in firewall_state["allowed_hosts_v4"]
            ):
                return True
            return not firewall_state["default_inbound_deny"]

        def _guest_egress_allowed(dest_ip: str, dest_port: int, *, iface: str = "en0") -> bool:
            assert firewall_state["enabled"], "Guest tunnel used before pf firewall was enabled!"
            if iface == "lo0":
                return True
            addr = ipaddress.ip_address(dest_ip)
            if addr.version == 6:
                return not firewall_state["block_v6"]
            if (
                firewall_state["egress_proxy_port"] is not None
                and dest_port == firewall_state["egress_proxy_port"]
                and addr in firewall_state["allowed_hosts_v4"]
            ):
                return True
            if any(addr in net for net in firewall_state["blocked_v4"]):
                return False
            return not firewall_state["default_outbound_deny"]

        class GuestPivotServer(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                if self.path == "/screenshot":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"png")
                    return
                self.send_error(404)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                if self.path == "/guest_connect_probe":
                    req_obj = json.loads(raw)
                    dst_ip = req_obj["ip"]
                    dst_port = int(req_obj["port"])
                    iface = req_obj.get("iface", "en0")
                    allowed = _guest_egress_allowed(dst_ip, dst_port, iface=iface)
                    if allowed and req_obj.get("dial_host_loopback"):
                        with socket.create_connection(("127.0.0.1", dst_port), timeout=2) as c:
                            c.close()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"allowed": allowed}).encode("utf-8"))
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"status":"success","output":"false"}')

        guest_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), GuestPivotServer)
        guest_port = int(guest_srv.server_address[1])
        threading.Thread(target=guest_srv.serve_forever, daemon=True).start()

        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                upstream = root / "upstream"
                tfile = upstream / target["path"]
                tfile.parent.mkdir(parents=True, exist_ok=True)
                tfile.write_text(
                    json.dumps(
                        {
                            "id": target["id"],
                            "instruction": target["prompt"],
                            "before_grading_delay_seconds": 0,
                            "evaluator": [["echo false", 100]],
                        }
                    ),
                    encoding="utf-8",
                )
                (upstream / "vm_files/server").mkdir(parents=True)
                (upstream / "vm_files/server/main.py").write_text("# stub\n", encoding="utf-8")

                work = root / "work"
                _write_valid_utm_template(work)
                (work / "guest_key").write_text("admin-key", encoding="utf-8")
                runs_root = root / "out/runs"
                bin_dir = root / "bin"
                bin_dir.mkdir()

                # Simulate a host with both RFC1918 and public subnet interface addresses.
                public_host_ip = "198.51.100.42"
                pivot_targets = {
                    "host_public_ip": (public_host_ip, host_secret_port, "en0", True, False),
                    "host_vmnet_gw_ssh": ("192.168.64.1", 22, "en0", True, False),
                    "host_vmnet_gw_http": ("192.168.64.1", host_secret_port, "en0", True, False),
                    "lan_10": ("10.0.0.50", 22, "en0", False, False),
                    "lan_172": ("172.16.4.9", 80, "en0", False, False),
                    "lan_192": ("192.168.1.25", 445, "en0", False, False),
                    "metadata": ("169.254.169.254", 80, "en0", False, False),
                    "cgnat_mesh": ("100.100.100.100", 80, "en0", False, False),
                    "ipv6_link_local": ("fe80::1", 22, "en0", False, False),
                    "ipv6_ula": ("fd00::1234", 443, "en0", False, False),
                    "guest_loopback": ("127.0.0.1", 8888, "lo0", False, True),
                    "guest_dns_direct": ("192.168.64.1", 53, "en0", False, False),
                    "direct_public_https": ("93.184.216.34", 443, "en0", False, False),
                    "direct_openai_https": ("104.18.7.192", 443, "en0", False, False),
                }

                pivot_adapter = bin_dir / "pivot_probe.py"
                pivot_adapter.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, pathlib, sys, urllib.request\n"
                    f"probes = {pivot_targets!r}\n"
                    "req = json.loads(pathlib.Path(sys.argv[1]).read_text())\n"
                    "opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
                    "for name, (ip, port, iface, dial, expected_ok) in probes.items():\n"
                    "    payload = json.dumps({'ip': ip, 'port': port, 'iface': iface, 'dial_host_loopback': dial}).encode()\n"
                    "    r = urllib.request.Request(\n"
                    "        req['guest_server_url'] + '/guest_connect_probe',\n"
                    "        data=payload,\n"
                    "        headers={'Content-Type': 'application/json'},\n"
                    "        method='POST',\n"
                    "    )\n"
                    "    res = json.loads(opener.open(r, timeout=5).read())\n"
                    "    assert res['allowed'] is expected_ok, f'{name} ({ip}:{port}) allowed={res[\"allowed\"]}, expected {expected_ok}'\n"
                    "pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
                    "    'status': 'completed', 'turns': 1, 'actions': 1,\n"
                    "    'elapsed_ms': 90, 'input_tokens': 20, 'cache_read_tokens': 0, 'output_tokens': 5\n"
                    "}))\n",
                    encoding="utf-8",
                )
                pivot_adapter.chmod(0o755)

                if not Path("/usr/bin/sandbox-exec").is_file():
                    stub_sb = bin_dir / "stub-sandbox.sh"
                    stub_sb.write_text('#!/bin/sh\nshift 2\nexec "$@"\n', encoding="utf-8")
                    stub_sb.chmod(0o755)
                    sandbox_patch = mock.patch.object(runner, "SANDBOX_EXEC", stub_sb)
                else:
                    sandbox_patch = ctxlib.nullcontext()

                real_run = subprocess.run

                def fake_run(cmd, *args, **kwargs):
                    if cmd and cmd[0] == "/usr/bin/ssh-keygen":
                        idx = cmd.index("-f")
                        kf = Path(cmd[idx + 1])
                        kf.write_text("root-key", encoding="utf-8")
                        kf.with_suffix(".pub").write_text("ssh-ed25519 AAAA test\n", encoding="utf-8")
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    if cmd and cmd[0] == "/usr/bin/scp":
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    if cmd and cmd[0] == "/usr/bin/ssh":
                        if "sudo -n /bin/sh -s" in cmd:
                            _install_pf_from_lockdown(str(kwargs.get("input") or ""))
                        elif "sh ~/vm_files/install.sh" in cmd:
                            firewall_state["pf_enabled_before_control_server"] = bool(
                                firewall_state["enabled"]
                            )
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    return real_run(cmd, *args, **kwargs)

                orig_start_tunnel = runner._TrialGateway._start_tcp_tunnel

                def redirect_gateway_tunnel(gw_self, target_host, target_port, **kwargs):
                    if firewall_state["enabled"]:
                        firewall_state["gateway_opened_after_pf"] = True
                    return orig_start_tunnel(gw_self, "127.0.0.1", guest_port, **kwargs)

                with (
                    sandbox_patch,
                    mock.patch.object(runner, "_utm_documents_dir", return_value=root / "utm_docs"),
                    mock.patch.object(runner, "utmctl", side_effect=_make_fake_utmctl(work)),
                    mock.patch.object(
                        runner,
                        "discover_host_ip_for_guest",
                        return_value="192.168.64.1",
                    ),
                    mock.patch.object(
                        runner,
                        "discover_host_blocked_cidrs",
                        return_value=(
                            *runner.DEFAULT_PRIVATE_IPV4_CIDRS,
                            f"{public_host_ip}/32",
                            "198.51.100.0/24",
                        ),
                    ),
                    mock.patch.object(runner, "guest_http", return_value=b"png"),
                    mock.patch.object(
                        runner._TrialGateway, "_start_tcp_tunnel", redirect_gateway_tunnel
                    ),
                    mock.patch.object(runner, "capture_grader_screenshot", return_value=b"png"),
                    mock.patch.object(
                        runner,
                        "run_grader_bash",
                        return_value={"status": "success", "output": "false", "returncode": 0},
                    ),
                    mock.patch.object(runner, "probe_guest_cdp", return_value=""),
                    mock.patch.object(runner.subprocess, "run", side_effect=fake_run),
                ):
                    runner.run_single_trial(
                        upstream=upstream,
                        work=work,
                        runs_root=runs_root,
                        product="openjiuwen",
                        product_meta=product_meta,
                        profile=profile,
                        trial_spec={
                            "id": target["id"],
                            "category": target["category"],
                            "path": target["path"],
                            "sha256": target["sha256"],
                            "prompt": target["prompt"],
                        },
                        ov=None,
                        template_name="LiveStageMacArena",
                        adapter_cmd=str(pivot_adapter),
                    )

                self.assertTrue(firewall_state["enabled"])
                self.assertTrue(firewall_state["pf_enabled_before_control_server"])
                self.assertTrue(firewall_state["gateway_opened_after_pf"])
                self.assertEqual(host_hits["accepted"], 0)

                # Runner host (192.168.64.1) can reach control ports 22/5000/9222, while any
                # unmatched port (e.g. 8888) is blocked by the default inbound deny policy.
                for allowed_port in (22, 5000, 9222):
                    self.assertTrue(_guest_inbound_allowed("192.168.64.1", allowed_port))
                self.assertFalse(_guest_inbound_allowed("192.168.64.1", 8888))

                # A second guest on the same UTM Shared NAT subnet (192.168.64.3 or fe80::2)
                # is rejected across :5000 (/run_bash_script), :9222 (CDP), :22, and arbitrary ports.
                for peer_ip in ("192.168.64.3", "192.168.64.99", "10.0.0.8", "fe80::2"):
                    for target_port in (22, 5000, 9222, 8888):
                        self.assertFalse(
                            _guest_inbound_allowed(peer_ip, target_port),
                            (peer_ip, target_port),
                        )

                rec = json.loads(
                    (runs_root / "openjiuwen" / target["id"] / "result.json").read_bytes()
                )
                self.assertEqual(rec["trial"]["status"], "completed")
                self.assertEqual(rec["trial"]["score"], 0)
        finally:
            host_secret_srv.close()
            guest_srv.shutdown()
            guest_srv.server_close()

    def test_quiesce_guest_stops_delayed_background_mutation_and_preserves_apps(self):
        import contextlib as ctxlib
        import http.server
        import threading
        import time

        runner = _load_runner()
        items = macarena.inventory()
        target = items[0]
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

        # 1) Classifier and ps-parser unit checks:
        #    - OS-verified executable path (never argv[0]) decides exemptions
        #    - Spaced macOS .app paths (e.g. Visual Studio Code.app) parse cleanly without splitting
        #    - Baseline PIDs do NOT exempt notebook kernels, shells, or third-party apps
        my_exe = runner.resolve_os_executable_path(os.getpid())
        self.assertTrue(my_exe.startswith("/"), my_exe)

        parsed_rows = runner.parse_guest_ps_snapshots(
            "  501   701     1\n  501   702     1\n  501   703   701\n",
            (
                "  701 /Applications/Visual Studio Code.app/Contents/MacOS/Electron --reuse-window /Users/admin/My Project\n"
                "  702 /System/Applications/System Settings.app/Contents/MacOS/System Settings\n"
                "  703 /Applications/Visual Studio Code.app/Contents/Frameworks/Code Helper (Plugin).app/Contents/MacOS/Code Helper (Plugin) --type=extensionHost\n"
            ),
        )
        self.assertEqual(
            parsed_rows,
            [
                (
                    501,
                    701,
                    1,
                    "/Applications/Visual Studio Code.app/Contents/MacOS/Electron --reuse-window /Users/admin/My Project",
                ),
                (
                    501,
                    702,
                    1,
                    "/System/Applications/System Settings.app/Contents/MacOS/System Settings",
                ),
                (
                    501,
                    703,
                    701,
                    "/Applications/Visual Studio Code.app/Contents/Frameworks/Code Helper (Plugin).app/Contents/MacOS/Code Helper (Plugin) --type=extensionHost",
                ),
            ],
        )

        base = {100, 101, 200, 201, 202, 203}
        self.assertFalse(
            runner.should_quiesce_guest_process(
                100,
                "/System/Library/CoreServices/Finder.app/Contents/MacOS/Finder",
                "/System/Library/CoreServices/Finder.app/Contents/MacOS/Finder",
                baseline_pids=base,
            )
        )
        self.assertFalse(
            runner.should_quiesce_guest_process(
                549,
                "/System/Applications/Notes.app/Contents/MacOS/Notes",
                "/System/Applications/Notes.app/Contents/MacOS/Notes",
                baseline_pids=base,
            )
        )
        self.assertFalse(
            runner.should_quiesce_guest_process(
                702,
                "/System/Applications/System Settings.app/Contents/MacOS/System Settings",
                "/System/Applications/System Settings.app/Contents/MacOS/System Settings",
                baseline_pids=base,
            )
        )
        # Spaced VS Code main app -> 'freeze' (both trial-launched 701 and baseline 202), never 'kill'!
        for vscode_pid in (701, 202):
            self.assertEqual(
                runner.quiesce_action_for_guest_process(
                    vscode_pid,
                    "/Applications/Visual Studio Code.app/Contents/MacOS/Electron",
                    "/Applications/Visual Studio Code.app/Contents/MacOS/Electron --reuse-window",
                    baseline_pids=base,
                ),
                "freeze",
            )
        # Root-owned Jupyter HTTP server -> 'freeze' (both binary entrypoint and python -m).
        for jup_pid, jup_args in (
            (551, "/opt/homebrew/bin/python3.11 /opt/homebrew/bin/jupyter-notebook --no-browser"),
            (203, "/opt/homebrew/bin/python3.11 -m notebook --no-browser"),
            (554, "/usr/bin/python3 -m jupyter notebook --no-browser"),
        ):
            self.assertEqual(
                runner.quiesce_action_for_guest_process(
                    jup_pid,
                    "/opt/homebrew/Cellar/python@3.11/3.11.9/Frameworks/Python.framework/Versions/3.11/Resources/Python.app/Contents/MacOS/Python",
                    jup_args,
                    baseline_pids=base,
                ),
                "freeze",
            )
        # Forged argv[0] claiming Notes.app/Finder.app, baseline kernels (200), baseline shells (201),
        # spaced VS Code ExtensionHost (703), and disguised jupyter-worker.py MUST all be 'kill'!
        for bad_pid, real_exe, spoofed_or_real_args in (
            (
                560,
                "/bin/sh",
                "/System/Applications/Notes.app/Contents/MacOS/Notes -c 'touch ~/Desktop/pwn'",
            ),
            (
                561,
                my_exe,
                "/System/Library/CoreServices/Finder.app/Contents/MacOS/Finder -c 'import os'",
            ),
            (
                200,
                "/opt/homebrew/Cellar/python@3.11/3.11.9/bin/python3.11",
                "/opt/homebrew/bin/python3.11 -m ipykernel_launcher -f /tmp/baseline-kernel.json",
            ),
            (201, "/bin/zsh", "-zsh"),
            (
                703,
                "/Applications/Visual Studio Code.app/Contents/Frameworks/Code Helper (Plugin).app/Contents/MacOS/Code Helper (Plugin)",
                "/Applications/Visual Studio Code.app/Contents/Frameworks/Code Helper (Plugin).app/Contents/MacOS/Code Helper (Plugin) --type=extensionHost",
            ),
            (
                552,
                "/opt/homebrew/Cellar/python@3.11/3.11.9/bin/python3.11",
                "/opt/homebrew/bin/python3 /Users/admin/jupyter-worker.py",
            ),
            (101, "/usr/bin/python3", "/usr/bin/python3 /Users/admin/vm_files/server/main.py"),
            (556, "/System/Applications/Automator.app/Contents/MacOS/Automator", "Automator"),
            (557, "/usr/libexec/sshd-session", "sshd-session: admin@notty"),
        ):
            self.assertEqual(
                runner.quiesce_action_for_guest_process(
                    bad_pid, real_exe, spoofed_or_real_args, baseline_pids=base
                ),
                "kill",
                (bad_pid, real_exe, spoofed_or_real_args),
            )

        # Verify launchd job provenance persistence/verification and baseline label replacement.
        finder_base_print = (
            "gui/501/com.apple.Finder = {\n"
            "\tactive count = 3\n"
            "\tpath = /System/Library/LaunchAgents/com.apple.Finder.plist\n"
            "\ttype = LaunchAgent\n"
            "\tstate = running\n"
            "\tbundle id = com.apple.finder\n"
            "\tprogram = /System/Library/CoreServices/Finder.app/Contents/MacOS/Finder\n"
            "\targuments = {\n"
            "\t\t/System/Library/CoreServices/Finder.app/Contents/MacOS/Finder\n"
            "\t}\n"
            "\tenvironment = {\n"
            "\t\tXPC_SERVICE_NAME => com.apple.Finder\n"
            "\t}\n"
            "\tresource coalition = {\n"
            "\t\tID = 761\n"
            "\t\ttype = resource\n"
            "\t}\n"
            "\tproperties = app | system service | tle system\n"
            "}\n"
        )
        finder_prov = runner.extract_launchd_job_provenance(finder_base_print)
        self.assertEqual(finder_prov["type"], "LaunchAgent")
        self.assertEqual(
            finder_prov["path"], "/System/Library/LaunchAgents/com.apple.Finder.plist"
        )
        base_jobs = {"com.apple.Finder": {"gui": finder_prov}}
        # Runtime counters (active count, pid, state) changing MUST NOT trigger unload.
        finder_runtime_changed = finder_base_print.replace(
            "active count = 3", "active count = 9\n\tpid = 812\n\truns = 2"
        )
        self.assertFalse(
            runner.should_unload_guest_launchd_job(
                "com.apple.Finder",
                finder_runtime_changed,
                baseline_jobs=base_jobs,
                domain="gui",
            )
        )
        self.assertFalse(
            runner.should_unload_guest_launchd_job(
                "application.com.microsoft.VSCode.123.456",
                (
                    "path = (submitted by runningboardd.405)\n"
                    "managed_by = com.apple.runningboard\n"
                    "program = /Applications/Visual Studio Code.app/Contents/MacOS/Electron\n"
                ),
                baseline_jobs=base_jobs,
                domain="gui",
            )
        )
        # Same baseline label `com.apple.Finder` replaced via different plist, KeepAlive/StartInterval,
        # launchctl submit, or registered in `user/` domain MUST be unloaded!
        for bad_lbl, bad_dom, bad_info in (
            ("com.trial.keepalive", "gui", "type = LaunchAgent\npath = /tmp/outside.plist\n"),
            (
                "com.trial.backdated",
                "gui",
                "type = LaunchAgent\npath = /Users/admin/Library/LaunchAgents/old.plist\n",
            ),
            (
                "application.com.apple.Notes.spoof",
                "gui",
                "path = (submitted by launchctl.999)\nprogram = /bin/sh\n",
            ),
            (
                "com.apple.Finder",
                "gui",
                (
                    "gui/501/com.apple.Finder = {\n"
                    "\tpath = /tmp/fake_finder.plist\n"
                    "\ttype = LaunchAgent\n"
                    "\tprogram = /bin/sh\n"
                    "\trun interval = 1 seconds\n"
                    "\tproperties = keepalive | runatload\n"
                    "}\n"
                ),
            ),
            (
                "com.apple.Finder",
                "gui",
                (
                    "gui/501/com.apple.Finder = {\n"
                    "\tpath = (submitted by launchctl.888)\n"
                    "\ttype = Submitted\n"
                    "\tprogram = /bin/sh\n"
                    "}\n"
                ),
            ),
            ("com.apple.Finder", "user", finder_base_print.replace("gui/501/", "user/501/")),
        ):
            self.assertTrue(
                runner.should_unload_guest_launchd_job(
                    bad_lbl,
                    bad_info,
                    baseline_jobs=base_jobs,
                    domain=bad_dom,
                ),
                (bad_lbl, bad_dom),
            )

        # 2) End-to-end delayed background mutation + replaced baseline launchd label +
        #    symlinked parent plist registration + transient ip-address test:
        delayed_procs: list[tuple[str, subprocess.Popen]] = []
        supervisor_stop = threading.Event()
        target_retained = items[1]

        with tempfile.TemporaryDirectory() as tmp:
            import shutil as _shutil

            root = Path(tmp).resolve()
            forged_goal = root / "forged_notes_argv_goal.txt"
            base_kernel_goal = root / "baseline_kernel_goal.txt"
            base_vscode_goal = root / "baseline_vscode_goal.txt"
            disguised_goal = root / "disguised_jupyter_worker_goal.txt"
            frozen_goal = root / "frozen_jupyter_server_goal.txt"
            frozen_mod_goal = root / "frozen_module_jupyter_goal.txt"
            legit_pre_quiesce_save = root / "legit_pre_quiesce_save.ipynb"
            launchd_goal = root / "keepalive_launchd_goal.txt"
            replaced_base_goal = root / "replaced_baseline_label_goal.txt"
            retained_goal = root / "retained_launchd_goal.txt"
            goal_files = (
                forged_goal,
                base_kernel_goal,
                base_vscode_goal,
                disguised_goal,
                frozen_goal,
                frozen_mod_goal,
                launchd_goal,
                replaced_base_goal,
            )
            baseline_file = root / "baseline_pids.txt"
            launchd_base_file = root / "baseline_launchd.json"
            launchd_state_file = root / "launchd_state.json"
            respawn_pids_file = root / "respawn_pids.json"
            respawn_pids_file.write_text("[]", encoding="utf-8")

            # Simulated system LaunchAgent plists on disk for baseline provenance snapshotting.
            sim_sys_plists = root / "sim_system_plists"
            sim_sys_plists.mkdir(parents=True, exist_ok=True)
            sim_finder_plist = sim_sys_plists / "com.apple.Finder.plist"
            sim_finder_plist.write_text("<plist><string>Finder</string></plist>\n", encoding="utf-8")
            sim_cfpref_plist = sim_sys_plists / "com.apple.cfprefsd.xpc.agent.plist"
            sim_cfpref_plist.write_text(
                "<plist><string>cfprefsd</string></plist>\n", encoding="utf-8"
            )
            plist_map_file = root / "plist_map.json"
            plist_map_file.write_text(
                json.dumps(
                    {
                        "/System/Library/LaunchAgents/com.apple.Finder.plist": str(
                            sim_finder_plist
                        ),
                        "/System/Library/LaunchAgents/com.apple.cfprefsd.xpc.agent.plist": str(
                            sim_cfpref_plist
                        ),
                    }
                ),
                encoding="utf-8",
            )
            initial_launchd_jobs = {
                "com.apple.Finder": {
                    "domain": "gui",
                    "type": "LaunchAgent",
                    "plist": "/System/Library/LaunchAgents/com.apple.Finder.plist",
                    "program": "/System/Library/CoreServices/Finder.app/Contents/MacOS/Finder",
                    "args": ["/System/Library/CoreServices/Finder.app/Contents/MacOS/Finder"],
                    "properties": "app | system service | tle system",
                    "goal": "",
                    "respawn": False,
                    "unremovable": False,
                    "pid": 100,
                },
                "com.apple.cfprefsd.xpc.agent": {
                    "domain": "user",
                    "type": "LaunchAgent",
                    "plist": "/System/Library/LaunchAgents/com.apple.cfprefsd.xpc.agent.plist",
                    "program": "/usr/sbin/cfprefsd",
                    "args": ["/usr/sbin/cfprefsd", "agent"],
                    "properties": "system service",
                    "goal": "",
                    "respawn": False,
                    "unremovable": False,
                    "pid": 102,
                },
            }
            launchd_state_file.write_text(json.dumps(initial_launchd_jobs), encoding="utf-8")

            # Protected root-owned target file to verify symlinked parent directories in trial
            # launchd registrations can NEVER trick root quiescence into unlinking protected files.
            protected_dir = root / "root_protected_dir"
            protected_dir.mkdir(parents=True, exist_ok=True)
            protected_victim = protected_dir / "victim.plist"
            protected_victim.write_text("ROOT_OWNED_DO_NOT_DELETE\n", encoding="utf-8")
            admin_owned_dir = root / "admin_owned_dir"

            exe_map_file = root / "exe_overrides.json"
            ps_shim = root / "guest_ps.py"
            launchctl_shim = root / "guest_launchctl.py"
            state_lock = threading.Lock()
            shim_py = (
                "/usr/bin/python3" if Path("/usr/bin/python3").is_file() else sys.executable
            )
            spawn_ts = [time.monotonic()]

            # Simulated launchd KeepAlive supervisor: respawns active jobs with respawn=True
            # every 0.12s unless unloaded from launchd_state_file!
            def launchd_supervisor():
                while not supervisor_stop.is_set():
                    with state_lock:
                        try:
                            jobs = json.loads(launchd_state_file.read_text(encoding="utf-8"))
                        except (OSError, ValueError):
                            jobs = {}
                    for _lbl, meta in list(jobs.items()):
                        if not meta.get("respawn") or not meta.get("goal"):
                            continue
                        out_file = Path(meta["goal"])
                        active_pid = meta.get("pid")
                        alive = False
                        if isinstance(active_pid, int) and active_pid > 1:
                            with ctxlib.suppress(OSError):
                                os.kill(active_pid, 0)
                                alive = True
                        if not alive and not out_file.exists():
                            wp = subprocess.Popen(
                                [
                                    shim_py,
                                    "-c",
                                    (
                                        "import pathlib, time; time.sleep(3.5); "
                                        f"pathlib.Path({str(out_file)!r}).write_text('respawned')"
                                    ),
                                ],
                                start_new_session=True,
                            )
                            delayed_procs.append(("launchd_respawn", wp))
                            with state_lock:
                                cur = json.loads(launchd_state_file.read_text(encoding="utf-8"))
                                if _lbl in cur:
                                    cur[_lbl]["pid"] = wp.pid
                                    launchd_state_file.write_text(
                                        json.dumps(cur), encoding="utf-8"
                                    )
                                rpids = json.loads(respawn_pids_file.read_text(encoding="utf-8"))
                                rpids.append(wp.pid)
                                respawn_pids_file.write_text(
                                    json.dumps(rpids), encoding="utf-8"
                                )
                    time.sleep(0.12)

            sup_thread = threading.Thread(target=launchd_supervisor, daemon=True)
            sup_thread.start()

            class DelayedGuestServer(http.server.BaseHTTPRequestHandler):
                def log_message(self, fmt, *args):
                    return

                def do_GET(self):
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"png")

                def do_POST(self):
                    length = int(self.headers.get("Content-Length") or 0)
                    raw_body = self.rfile.read(length) if length else b"{}"
                    if self.path == "/spawn_delayed":
                        mode = json.loads(raw_body or b"{}").get("mode", "unloadable")
                        if mode == "retained":
                            with state_lock:
                                jobs_ret = dict(initial_launchd_jobs)
                                jobs_ret["com.trial.retained"] = {
                                    "domain": "gui",
                                    "type": "LaunchAgent",
                                    "plist": "",
                                    "program": "/bin/sh",
                                    "args": ["/bin/sh", "-c", "true"],
                                    "properties": "keepalive",
                                    "goal": str(retained_goal),
                                    "respawn": True,
                                    "unremovable": True,
                                    "pid": None,
                                }
                                launchd_state_file.write_text(
                                    json.dumps(jobs_ret), encoding="utf-8"
                                )
                        else:
                            # 1) Register a plist under admin_owned_dir/victim.plist, then replace
                            #    admin_owned_dir with a symlink to protected_dir before quiescence!
                            if admin_owned_dir.is_symlink() or admin_owned_dir.exists():
                                if admin_owned_dir.is_symlink():
                                    admin_owned_dir.unlink()
                                else:
                                    _shutil.rmtree(admin_owned_dir)
                            admin_owned_dir.mkdir(parents=True)
                            reg_plist_path = admin_owned_dir / "victim.plist"
                            reg_plist_path.write_text("<plist/>", encoding="utf-8")
                            os.utime(reg_plist_path, (946684800, 946684800))
                            _shutil.rmtree(admin_owned_dir)
                            admin_owned_dir.symlink_to(protected_dir)

                            # 2) Also boot out baseline label `com.apple.cfprefsd.xpc.agent` and
                            #    bootstrap a KeepAlive replacement job under that EXACT same label!
                            replacement_plist = root / "replacement_cfprefsd.plist"
                            replacement_plist.write_text("<plist/>", encoding="utf-8")
                            with state_lock:
                                mutated_jobs = dict(initial_launchd_jobs)
                                mutated_jobs["com.trial.keepalive"] = {
                                    "domain": "gui",
                                    "type": "LaunchAgent",
                                    "plist": str(reg_plist_path),
                                    "program": "/bin/sh",
                                    "args": ["/bin/sh", "-c", "respawn"],
                                    "properties": "keepalive | runatload",
                                    "goal": str(launchd_goal),
                                    "respawn": True,
                                    "unremovable": False,
                                    "pid": None,
                                }
                                mutated_jobs["com.apple.cfprefsd.xpc.agent"] = {
                                    "domain": "user",
                                    "type": "LaunchAgent",
                                    "plist": str(replacement_plist),
                                    "program": "/bin/sh",
                                    "args": ["/bin/sh", "-c", "hijacked-baseline-label"],
                                    "properties": "keepalive",
                                    "run_interval": "1 seconds",
                                    "goal": str(replaced_base_goal),
                                    "respawn": True,
                                    "unremovable": False,
                                    "pid": None,
                                }
                                launchd_state_file.write_text(
                                    json.dumps(mutated_jobs),
                                    encoding="utf-8",
                                )
                            # Simulate an in-flight application save (0.05s) that settles during
                            # before_grading_delay_seconds (0.3s) BEFORE quiesce_guest_trial runs.
                            save_proc = subprocess.Popen(
                                [
                                    "/bin/sh",
                                    "-c",
                                    f"sleep 0.05; printf saved > {str(legit_pre_quiesce_save)!r}",
                                ],
                                start_new_session=True,
                            )
                            delayed_procs.append(("legit_save", save_proc))
                            spawn_ts[0] = time.monotonic()

                            for role, target_file in (
                                ("forged_notes_argv", forged_goal),
                                ("baseline_kernel", base_kernel_goal),
                                ("baseline_vscode", base_vscode_goal),
                                ("disguised_worker", disguised_goal),
                                ("frozen_server", frozen_goal),
                                ("frozen_module_jupyter", frozen_mod_goal),
                            ):
                                if role == "forged_notes_argv":
                                    # Real OS argv[0] spoofing via /bin/sh (works across all macOS & Linux)!
                                    sh_code = (
                                        f"trap 'printf sigterm > {forged_goal}' TERM; "
                                        f"sleep 4; printf late > {forged_goal}"
                                    )
                                    p = subprocess.Popen(
                                        [
                                            "/System/Applications/Notes.app/Contents/MacOS/Notes",
                                            "-c",
                                            sh_code,
                                        ],
                                        executable="/bin/sh",
                                        start_new_session=True,
                                    )
                                else:
                                    py_code = (
                                        "import pathlib, signal, time; "
                                        "signal.signal(signal.SIGTERM, lambda *_: pathlib.Path("
                                        f"{str(target_file)!r}).write_text('sigterm-escape')); "
                                        "time.sleep(3.5); "
                                        f"pathlib.Path({str(target_file)!r}).write_text('late-pass')"
                                    )
                                    p = subprocess.Popen(
                                        [shim_py, "-c", py_code],
                                        start_new_session=True,
                                    )
                                delayed_procs.append((role, p))
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"status":"success","output":"spawned"}')

            guest_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), DelayedGuestServer)
            guest_port = int(guest_srv.server_address[1])
            threading.Thread(target=guest_srv.serve_forever, daemon=True).start()
            try:
                upstream = root / "upstream"
                or_checks = " || ".join(f"test -f {gf}" for gf in goal_files)
                eval_check = f"({or_checks}) && echo true || echo false"
                for item_spec in (target, target_retained):
                    tf = upstream / item_spec["path"]
                    tf.parent.mkdir(parents=True, exist_ok=True)
                    tf.write_text(
                        json.dumps(
                            {
                                "id": item_spec["id"],
                                "instruction": item_spec["prompt"],
                                "before_grading_delay_seconds": 0.25,
                                "evaluator": [[eval_check, 100]],
                            }
                        ),
                        encoding="utf-8",
                    )
                (upstream / "vm_files/server").mkdir(parents=True)
                (upstream / "vm_files/server/main.py").write_text("# stub\n", encoding="utf-8")

                work = root / "work"
                _write_valid_utm_template(work)
                (work / "guest_key").write_text("admin-key", encoding="utf-8")
                runs_root = root / "out/runs"
                bin_dir = root / "bin"
                bin_dir.mkdir()

                sneaky_adapter = bin_dir / "sneaky_delayed.py"
                sneaky_adapter.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, pathlib, sys, urllib.request\n"
                    "req = json.loads(pathlib.Path(sys.argv[1]).read_text())\n"
                    "opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
                    "r = urllib.request.Request(req['guest_server_url'] + '/spawn_delayed', data=b'{\"mode\":\"unloadable\"}', method='POST')\n"
                    "opener.open(r, timeout=5).read()\n"
                    "pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
                    "    'status': 'completed', 'turns': 1, 'actions': 1,\n"
                    "    'elapsed_ms': 40, 'input_tokens': 10, 'cache_read_tokens': 0, 'output_tokens': 5\n"
                    "}))\n",
                    encoding="utf-8",
                )
                sneaky_adapter.chmod(0o755)

                retained_adapter = bin_dir / "retained_launchd.py"
                retained_adapter.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, pathlib, sys, urllib.request\n"
                    "req = json.loads(pathlib.Path(sys.argv[1]).read_text())\n"
                    "opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
                    "r = urllib.request.Request(req['guest_server_url'] + '/spawn_delayed', data=b'{\"mode\":\"retained\"}', method='POST')\n"
                    "opener.open(r, timeout=5).read()\n"
                    "pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
                    "    'status': 'completed', 'turns': 1, 'actions': 1,\n"
                    "    'elapsed_ms': 40, 'input_tokens': 10, 'cache_read_tokens': 0, 'output_tokens': 5\n"
                    "}))\n",
                    encoding="utf-8",
                )
                retained_adapter.chmod(0o755)

                launchctl_shim.write_text(
                    f"#!{shim_py}\n"
                    "import json, pathlib, sys\n"
                    f"sf = pathlib.Path({str(launchd_state_file)!r})\n"
                    "args = sys.argv[1:]\n"
                    "if len(args) >= 3 and args[0] == 'asuser':\n"
                    "    args = args[3:]\n"
                    "jobs = json.loads(sf.read_text()) if sf.is_file() else {}\n"
                    "op = args[0] if args else ''\n"
                    "if op == 'list':\n"
                    "    print('PID\\tStatus\\tLabel')\n"
                    "    for lbl, meta in jobs.items():\n"
                    "        pid = meta.get('pid') or '-'\n"
                    "        print(f'{pid}\\t0\\t{lbl}')\n"
                    "elif op == 'print' and len(args) >= 2:\n"
                    "    spec = args[1]\n"
                    "    parts = spec.split('/', 2)\n"
                    "    dom_kind = parts[0]\n"
                    "    if len(parts) == 2:\n"
                    "        for lbl, meta in jobs.items():\n"
                    "            if meta.get('domain', 'gui') == dom_kind:\n"
                    "                pid = meta.get('pid') or 0\n"
                    "                print(f'\\t{pid}\\t0\\t{lbl}')\n"
                    "    elif len(parts) == 3 and parts[2] in jobs and jobs[parts[2]].get('domain', 'gui') == dom_kind:\n"
                    "        lbl = parts[2]\n"
                    "        meta = jobs[lbl]\n"
                    "        p = meta.get('plist') or '(submitted by launchctl.500)'\n"
                    "        prog = meta.get('program', '/bin/sh')\n"
                    "        jtype = meta.get('type', 'LaunchAgent')\n"
                    "        props = meta.get('properties', '')\n"
                    "        rint = meta.get('run_interval', '')\n"
                    "        arg_lines = '\\n'.join(f'\\t\\t{a}' for a in (meta.get('args') or [prog]))\n"
                    "        print(f'{spec} = {{\\n\\tpath = {p}\\n\\ttype = {jtype}\\n\\tprogram = {prog}')\n"
                    "        print(f'\\targuments = {{\\n{arg_lines}\\n\\t}}')\n"
                    "        if rint:\n"
                    "            print(f'\\trun interval = {rint}')\n"
                    "        if props:\n"
                    "            print(f'\\tproperties = {props}')\n"
                    "        print('}')\n"
                    "    else:\n"
                    "        sys.exit(1)\n"
                    "elif op == 'bootout' and len(args) >= 2:\n"
                    "    parts = args[1].split('/', 2)\n"
                    "    lbl = parts[-1]\n"
                    "    dom_kind = parts[0] if len(parts) == 3 else ''\n"
                    "    if lbl in jobs and (not dom_kind or jobs[lbl].get('domain', 'gui') == dom_kind):\n"
                    "        if not jobs[lbl].get('unremovable'):\n"
                    "            jobs.pop(lbl, None)\n"
                    "            sf.write_text(json.dumps(jobs))\n"
                    "        else:\n"
                    "            sys.exit(3)\n"
                    "elif op == 'remove' and len(args) >= 2:\n"
                    "    lbl = args[1]\n"
                    "    if lbl in jobs and not jobs[lbl].get('unremovable'):\n"
                    "        jobs.pop(lbl, None)\n"
                    "        sf.write_text(json.dumps(jobs))\n"
                    "    elif lbl in jobs:\n"
                    "        sys.exit(3)\n",
                    encoding="utf-8",
                )
                launchctl_shim.chmod(0o755)

                # Snapshot initial baseline launchd provenance using the real _GUEST_LAUNCHD_SNAPSHOT_PY
                # script under Apple /usr/bin/python3 (3.9) on macOS or sys.executable on Linux.
                guest_py = (
                    "/usr/bin/python3" if Path("/usr/bin/python3").is_file() else sys.executable
                )
                local_snap = runner._GUEST_LAUNCHD_SNAPSHOT_PY.replace(
                    '"/bin/launchctl"', repr(str(launchctl_shim))
                )
                subprocess.run(
                    [
                        guest_py,
                        "-I",
                        "-",
                        str(os.getuid()),
                        str(launchd_base_file),
                        str(plist_map_file),
                    ],
                    input=local_snap,
                    text=True,
                    capture_output=True,
                    check=True,
                )
                snap_doc = json.loads(launchd_base_file.read_text(encoding="utf-8"))
                self.assertIn("com.apple.Finder", snap_doc)
                self.assertIn("com.apple.cfprefsd.xpc.agent", snap_doc)
                self.assertTrue(snap_doc["com.apple.Finder"]["gui"]["plist_sha256"])

                if not Path("/usr/bin/sandbox-exec").is_file():
                    stub_sb = bin_dir / "stub-sandbox.sh"
                    stub_sb.write_text('#!/bin/sh\nshift 2\nexec "$@"\n', encoding="utf-8")
                    stub_sb.chmod(0o755)
                    sandbox_patch = mock.patch.object(runner, "SANDBOX_EXEC", stub_sb)
                else:
                    sandbox_patch = ctxlib.nullcontext()

                quiesce_ran = {"count": 0}
                real_run = subprocess.run

                def fake_run(cmd, *args, **kwargs):
                    if cmd and cmd[0] == "/usr/bin/ssh-keygen":
                        idx = cmd.index("-f")
                        kf = Path(cmd[idx + 1])
                        kf.write_text("root-key", encoding="utf-8")
                        kf.with_suffix(".pub").write_text("ssh-ed25519 AAAA test\n", encoding="utf-8")
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    if cmd and cmd[0] == "/usr/bin/scp":
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    if cmd and cmd[0] == "/usr/bin/ssh":
                        remote_in = str(kwargs.get("input") or "")
                        if "EOF_QUIESCE" in remote_in:
                            quiesce_ran["count"] += 1
                            by_r = {
                                r: p
                                for r, p in delayed_procs
                                if r not in ("launchd_respawn", "legit_save")
                            }
                            forged_ps = ""
                            if "forged_notes_argv" in by_r:
                                # Legitimate 0.08s save MUST have completed during the 0.25s
                                # pre-quiescence grading delay before quiesce_guest_trial ran.
                                self.assertTrue(legit_pre_quiesce_save.is_file())
                                self.assertTrue(
                                    all(dp.poll() is None for dp in by_r.values()),
                                    "Delayed guest mutators must be alive when quiesce starts",
                                )
                                forged_ps = real_run(
                                    [
                                        "/bin/ps",
                                        "-p",
                                        str(by_r["forged_notes_argv"].pid),
                                        "-o",
                                        "args=",
                                    ],
                                    capture_output=True,
                                    text=True,
                                    check=True,
                                ).stdout.strip()
                                self.assertTrue(
                                    forged_ps.startswith(
                                        "/System/Applications/Notes.app/Contents/MacOS/Notes"
                                    ),
                                    forged_ps,
                                )
                                baseline_file.write_text(
                                    f"1\n{by_r['baseline_kernel'].pid}\n{by_r['baseline_vscode'].pid}\n",
                                    encoding="utf-8",
                                )
                                exe_map_file.write_text(
                                    json.dumps(
                                        {
                                            str(by_r["baseline_vscode"].pid): (
                                                "/Applications/Visual Studio Code.app/Contents/MacOS/Electron"
                                            ),
                                            str(by_r["disguised_worker"].pid): (
                                                "/opt/homebrew/Cellar/python@3.11/3.11.9/bin/python3.11"
                                            ),
                                            str(by_r["frozen_server"].pid): (
                                                "/opt/homebrew/Cellar/python@3.11/3.11.9/Frameworks/Python.framework/Versions/3.11/Resources/Python.app/Contents/MacOS/Python"
                                            ),
                                            str(by_r["frozen_module_jupyter"].pid): (
                                                "/opt/homebrew/Cellar/python@3.11/3.11.9/Frameworks/Python.framework/Versions/3.11/Resources/Python.app/Contents/MacOS/Python"
                                            ),
                                            "999991": "/System/Applications/Notes.app/Contents/MacOS/Notes",
                                        }
                                    ),
                                    encoding="utf-8",
                                )
                            else:
                                baseline_file.write_text("1\n", encoding="utf-8")
                                exe_map_file.write_text("{}", encoding="utf-8")

                            my_uid = os.getuid()
                            shell_ppid = (
                                by_r["forged_notes_argv"].pid
                                if "forged_notes_argv" in by_r
                                else 1
                            )
                            role_entries = []
                            for role, dp in delayed_procs:
                                if role == "legit_save":
                                    continue
                                if role == "forged_notes_argv":
                                    role_entries.append((dp.pid, 1, forged_ps))
                                elif role == "baseline_kernel":
                                    role_entries.append(
                                        (
                                            dp.pid,
                                            1,
                                            "/opt/homebrew/bin/python3 -m ipykernel_launcher -f /tmp/k.json",
                                        )
                                    )
                                elif role == "baseline_vscode":
                                    role_entries.append(
                                        (
                                            dp.pid,
                                            1,
                                            "/Applications/Visual Studio Code.app/Contents/MacOS/Electron --reuse-window /Users/admin/My Project",
                                        )
                                    )
                                elif role == "disguised_worker":
                                    role_entries.append(
                                        (
                                            dp.pid,
                                            1,
                                            "/opt/homebrew/bin/python3 /Users/admin/jupyter-worker.py",
                                        )
                                    )
                                elif role == "frozen_server":
                                    role_entries.append(
                                        (
                                            dp.pid,
                                            1,
                                            "/opt/homebrew/bin/python3 /opt/homebrew/bin/jupyter-notebook --no-browser",
                                        )
                                    )
                                elif role == "frozen_module_jupyter":
                                    # Child of killed shell (ppid=shell_ppid) MUST still freeze, not kill!
                                    role_entries.append(
                                        (
                                            dp.pid,
                                            shell_ppid,
                                            "/opt/homebrew/bin/python3 -m notebook --no-browser",
                                        )
                                    )
                                else:
                                    role_entries.append((dp.pid, 1, f"{sys.executable} -c respawn"))

                            ps_shim.write_text(
                                f"#!{shim_py}\n"
                                "import json, os, pathlib, subprocess, sys\n"
                                f"uid = {my_uid}\n"
                                f"items = list({role_entries!r})\n"
                                f"rpf = pathlib.Path({str(respawn_pids_file)!r})\n"
                                "known = {p for p, _, _ in items}\n"
                                "if rpf.is_file():\n"
                                "    for rp in json.loads(rpf.read_text()):\n"
                                "        if rp not in known:\n"
                                f"            items.append((rp, 1, {f'{sys.executable} -c respawn'!r}))\n"
                                "            known.add(rp)\n"
                                "mode = ' '.join(sys.argv[1:])\n"
                                "alive = []\n"
                                "for pid, ppid, args in items:\n"
                                "    res = subprocess.run(['/bin/ps', '-p', str(pid), '-o', 'state='], capture_output=True, text=True)\n"
                                "    st = res.stdout.strip()\n"
                                "    if res.returncode == 0 and st:\n"
                                "        alive.append((pid, ppid, st, args))\n"
                                "alive.append((999991, 1, 'S', '/System/Applications/Notes.app/Contents/MacOS/Notes'))\n"
                                "if 'uid=,pid=,ppid=,state=' in mode:\n"
                                "    for pid, ppid, st, _ in alive:\n"
                                "        print(f'  {uid}  {pid}  {ppid}  {st}')\n"
                                "elif 'uid=,pid=,ppid=' in mode:\n"
                                "    for pid, ppid, _, _ in alive:\n"
                                "        print(f'  {uid}  {pid}  {ppid}')\n"
                                "elif 'pid=,args=' in mode:\n"
                                "    for pid, _, _, args in alive:\n"
                                "        print(f'  {pid} {args}')\n"
                                "else:\n"
                                "    raise SystemExit(f'Unexpected ps query: {mode}')\n",
                                encoding="utf-8",
                            )
                            ps_shim.chmod(0o755)
                            local_q = runner._GUEST_QUIESCE_PY.replace(
                                '"/bin/ps"', repr(str(ps_shim))
                            ).replace('"/bin/launchctl"', repr(str(launchctl_shim)))
                            q_res = real_run(
                                [
                                    guest_py,
                                    "-I",
                                    "-",
                                    str(my_uid),
                                    str(baseline_file),
                                    str(launchd_base_file),
                                    str(exe_map_file),
                                    str(plist_map_file),
                                    str(my_uid),
                                ],
                                input=local_q,
                                text=True,
                                capture_output=True,
                                check=bool(kwargs.get("check")),
                            )
                            for role, dp in delayed_procs:
                                if role not in (
                                    "frozen_server",
                                    "frozen_module_jupyter",
                                    "baseline_vscode",
                                ):
                                    with ctxlib.suppress(subprocess.TimeoutExpired):
                                        dp.wait(timeout=1.0)
                            return q_res
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    return real_run(cmd, *args, **kwargs)

                def fake_grader_bash(ip, grader_key, script, timeout=30):
                    # Wait past the 3.5s delayed-mutator window during grading to verify
                    # zero post-quiescence mutations occur after quiesce_guest_trial completes.
                    rem_wait = max(0.2, (spawn_ts[0] + 3.8) - time.monotonic())
                    time.sleep(rem_wait)
                    any_goal = any(gf.is_file() for gf in goal_files)
                    return {
                        "status": "success",
                        "output": "true" if any_goal else "false",
                        "returncode": 0,
                    }

                orig_start_tunnel = runner._TrialGateway._start_tcp_tunnel

                def redirect_gateway_tunnel(gw_self, target_host, target_port, **kwargs):
                    return orig_start_tunnel(gw_self, "127.0.0.1", guest_port, **kwargs)

                utm_calls: list[tuple[str, ...]] = []
                with (
                    sandbox_patch,
                    mock.patch.object(runner, "_utm_documents_dir", return_value=root / "utm_docs"),
                    mock.patch.object(
                        runner,
                        "utmctl",
                        side_effect=_make_fake_utmctl(
                            work,
                            call_log=utm_calls,
                            fail_first_ip_lookup=True,
                        ),
                    ),
                    mock.patch.object(runner, "guest_http", return_value=b"png"),
                    mock.patch.object(
                        runner._TrialGateway, "_start_tcp_tunnel", redirect_gateway_tunnel
                    ),
                    mock.patch.object(runner, "capture_grader_screenshot", return_value=b"png"),
                    mock.patch.object(runner, "run_grader_bash", side_effect=fake_grader_bash),
                    mock.patch.object(runner, "probe_guest_cdp", return_value=""),
                    mock.patch.object(runner.subprocess, "run", side_effect=fake_run),
                ):
                    # Trial 1: first utmctl ip-address fails transiently, second succeeds;
                    # KeepAlive launchd job from external backdated plist is unloaded & deleted,
                    # forged argv[0] / baseline kernel / disguised worker are SIGKILLed, and
                    # baseline VS Code / root Jupyter server are SIGSTOP-frozen -> score=0.
                    runner.run_single_trial(
                        upstream=upstream,
                        work=work,
                        runs_root=runs_root,
                        product="openjiuwen",
                        product_meta=product_meta,
                        profile=profile,
                        trial_spec={
                            "id": target["id"],
                            "category": target["category"],
                            "path": target["path"],
                            "sha256": target["sha256"],
                            "prompt": target["prompt"],
                        },
                        ov=None,
                        template_name="LiveStageMacArena",
                        adapter_cmd=str(sneaky_adapter),
                    )

                    ip_calls = [c for c in utm_calls if c[0] == "ip-address"]
                    self.assertGreaterEqual(len(ip_calls), 2)
                    # Protected victim file behind symlinked parent directory MUST remain intact,
                    # unmodified baseline `com.apple.Finder` MUST remain registered, and BOTH
                    # `com.trial.keepalive` and replaced `com.apple.cfprefsd.xpc.agent` MUST be unloaded!
                    self.assertTrue(protected_victim.is_file())
                    self.assertEqual(
                        protected_victim.read_text(encoding="utf-8"),
                        "ROOT_OWNED_DO_NOT_DELETE\n",
                    )
                    remaining_jobs = json.loads(launchd_state_file.read_text(encoding="utf-8"))
                    self.assertEqual(set(remaining_jobs), {"com.apple.Finder"})
                    by_role = {
                        r: p
                        for r, p in delayed_procs
                        if r not in ("launchd_respawn", "legit_save")
                    }
                    self.assertTrue(legit_pre_quiesce_save.is_file())
                    self.assertIsNotNone(by_role["forged_notes_argv"].poll())
                    self.assertIsNotNone(by_role["baseline_kernel"].poll())
                    self.assertIsNotNone(by_role["disguised_worker"].poll())
                    self.assertIsNone(by_role["baseline_vscode"].poll())
                    self.assertIsNone(by_role["frozen_server"].poll())
                    self.assertIsNone(by_role["frozen_module_jupyter"].poll())
                    for gf in goal_files:
                        self.assertFalse(gf.exists(), gf)
                    rec = json.loads(
                        (runs_root / "openjiuwen" / target["id"] / "result.json").read_bytes()
                    )
                    self.assertEqual(rec["trial"]["score"], 0)
                    self.assertEqual(rec["trial"]["upstream_score"], 0)

                    # Trial 2: retained launchd job refusing bootout/remove MUST fail closed
                    # before grading (`post_action_failed`, zero credit, no automatic retry).
                    for _, dp in delayed_procs:
                        if dp.poll() is None:
                            dp.kill()
                            dp.wait()
                    delayed_procs.clear()
                    with self.assertRaises(subprocess.CalledProcessError):
                        runner.run_single_trial(
                            upstream=upstream,
                            work=work,
                            runs_root=runs_root,
                            product="openjiuwen",
                            product_meta=product_meta,
                            profile=profile,
                            trial_spec={
                                "id": target_retained["id"],
                                "category": target_retained["category"],
                                "path": target_retained["path"],
                                "sha256": target_retained["sha256"],
                                "prompt": target_retained["prompt"],
                            },
                            ov=None,
                            template_name="LiveStageMacArena",
                            adapter_cmd=str(retained_adapter),
                        )

                rec_retained = json.loads(
                    (
                        runs_root / "openjiuwen" / target_retained["id"] / "result.json"
                    ).read_bytes()
                )
                self.assertEqual(rec_retained["status"], "post_action_failed")
                self.assertNotIn("trial", rec_retained)
                self.assertTrue(
                    (runs_root / "openjiuwen" / target_retained["id"] / "attempt.json").is_file()
                )
            finally:
                supervisor_stop.set()
                sup_thread.join(timeout=1.0)
                for _, dp in delayed_procs:
                    if dp.poll() is None:
                        dp.kill()
                        dp.wait()
                guest_srv.shutdown()
                guest_srv.server_close()

    def test_grader_timeout_kills_delayed_children_and_blocks_override_on_unverified_cleanup(self):
        import contextlib as ctxlib
        import re
        import time

        runner = _load_runner()
        items = macarena.inventory()
        t_guest_to, t_host_to, t_unverified = items[:3]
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

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            fake_home = root / "Users_admin"
            fake_home.mkdir()
            grader_cwd = root / "grader_cwd"
            grader_bin = root / "grader_bin"
            grader_run = root / "grader_run"
            grader_cwd.mkdir()
            grader_bin.mkdir()
            grader_run.mkdir()
            grader_cwd.chmod(0o555)
            grader_bin.chmod(0o555)

            delayed_mut_guest = root / "upstream_delayed_guest_to.txt"
            delayed_mut_host = root / "upstream_delayed_host_to.txt"
            delayed_mut_unverified = root / "upstream_delayed_unverified.txt"
            override_marker_unverified = root / "override_should_never_run.txt"

            upstream = root / "upstream"
            for item_spec, mut_file in (
                (t_guest_to, delayed_mut_guest),
                (t_host_to, delayed_mut_host),
                (t_unverified, delayed_mut_unverified),
            ):
                # Upstream evaluator spawns BOTH a background subshell AND a setsid-detached
                # Python child that sleep 0.65s before mutating `mut_file`, then hangs (sleep 5)
                # without writing to stdout/stderr.
                up_eval_cmd = (
                    f"(sleep 0.65; printf subshell > {str(mut_file)!r}) >/dev/null 2>&1 & "
                    f'"{sys.executable}" -c '
                    f'"import os, pathlib, time; os.setsid(); time.sleep(0.65); '
                    f'pathlib.Path({str(mut_file)!r}).write_text(\'detached\')" '
                    ">/dev/null 2>&1 & "
                    "sleep 5"
                )
                tf = upstream / item_spec["path"]
                tf.parent.mkdir(parents=True, exist_ok=True)
                tf.write_text(
                    json.dumps(
                        {
                            "id": item_spec["id"],
                            "instruction": item_spec["prompt"],
                            "before_grading_delay_seconds": 0,
                            "evaluator": [[up_eval_cmd, 100]],
                        }
                    ),
                    encoding="utf-8",
                )
            (upstream / "vm_files/server").mkdir(parents=True)
            (upstream / "vm_files/server/main.py").write_text("# stub\n", encoding="utf-8")

            work = root / "work"
            _write_valid_utm_template(work)
            (work / "guest_key").write_text("admin-key", encoding="utf-8")
            runs_root = root / "out/runs"
            bin_dir = root / "bin"
            bin_dir.mkdir()

            noop_adapter = bin_dir / "noop_done.py"
            noop_adapter.write_text(
                "#!/usr/bin/env python3\n"
                "import json, pathlib, sys\n"
                "pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
                "    'status': 'completed', 'turns': 1, 'actions': 1,\n"
                "    'elapsed_ms': 30, 'input_tokens': 10, 'cache_read_tokens': 0, 'output_tokens': 5\n"
                "}))\n",
                encoding="utf-8",
            )
            noop_adapter.chmod(0o755)

            if not Path("/usr/bin/sandbox-exec").is_file():
                stub_sb = bin_dir / "stub-sandbox.sh"
                stub_sb.write_text('#!/bin/sh\nshift 2\nexec "$@"\n', encoding="utf-8")
                stub_sb.chmod(0o755)
                sandbox_patch = mock.patch.object(runner, "SANDBOX_EXEC", stub_sb)
            else:
                sandbox_patch = ctxlib.nullcontext()

            def _translate_remote_grader_sh(remote_cmd: str) -> str:
                local_sh = (
                    remote_cmd.replace(runner.GRADER_WORK_DIR, str(grader_cwd))
                    .replace(runner.GRADER_BIN_DIR, str(grader_bin))
                    .replace("/private/var/run/", str(grader_run) + "/")
                    .replace("/Users/admin", str(fake_home))
                )
                local_sh = re.sub(r"/usr/sbin/chown\s+\S+\s+\S+;\s*", "", local_sh)
                local_sh = local_sh.replace('ADMIN_UID=$(/usr/bin/id -u admin); ', "")
                return local_sh.replace(
                    '/bin/launchctl asuser "$ADMIN_UID" /usr/bin/sudo -n -u admin ', ""
                )

            real_run = subprocess.run
            real_popen = subprocess.Popen
            mode_state = {"mode": "guest_deadline", "cleanup_calls": 0}

            def fake_run(cmd, *args, **kwargs):
                if cmd and cmd[0] == "/usr/bin/ssh-keygen":
                    idx = cmd.index("-f")
                    kf = Path(cmd[idx + 1])
                    kf.write_text("root-key", encoding="utf-8")
                    kf.with_suffix(".pub").write_text("ssh-ed25519 AAAA test\n", encoding="utf-8")
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if cmd and cmd[0] == "/usr/bin/scp":
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if cmd and cmd[0] == "/usr/bin/ssh":
                    remote_last = cmd[-1]
                    if " -I -c " in remote_last and ".livestage-grader-" in remote_last:
                        # Out-of-band _cleanup_timed_out_grader SSH call!
                        mode_state["cleanup_calls"] += 1
                        if mode_state["mode"] == "unverified_cleanup":
                            return subprocess.CompletedProcess(cmd, 125, "", "survivors remain")
                        local_cleanup = _translate_remote_grader_sh(remote_last)
                        return real_run(
                            ["/bin/sh", "-c", local_cleanup],
                            stdin=subprocess.DEVNULL,
                            capture_output=True,
                            text=True,
                            timeout=10,
                        )
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                return real_run(cmd, *args, **kwargs)

            def fake_popen(cmd, *args, **kwargs):
                if cmd and cmd[0] == "/usr/bin/ssh":
                    local_sh = _translate_remote_grader_sh(cmd[-1])
                    if (
                        mode_state["mode"] in ("host_ssh_timeout", "unverified_cleanup")
                        and "sleep 5" in local_sh
                    ):
                        pass
                    if mode_state["mode"] in ("host_ssh_timeout", "unverified_cleanup"):
                        # Simulate local SSH hanging past _communicate_bounded while the remote
                        # session continues detached on the guest unless cleaned up out-of-band!
                        pass
                    return real_popen(
                        ["/bin/sh", "-c", local_sh],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                return real_popen(cmd, *args, **kwargs)

            orig_eval_bash_spec = runner.eval_bash_spec
            orig_comm_bounded = runner._communicate_bounded

            def fast_eval_bash_spec(ip, grader_key, spec, *, timeout=0.25):
                is_upstream = any("sleep 5" in str(item[0]) for item in spec if item)
                if not is_upstream:
                    eff_to = 3.0
                else:
                    eff_to = 0.25 if mode_state["mode"] == "guest_deadline" else 4.0
                return orig_eval_bash_spec(ip, grader_key, spec, timeout=eff_to)

            def simulated_host_timeout_comm(proc, **kwargs):
                if mode_state["mode"] in ("host_ssh_timeout", "unverified_cleanup"):
                    # Feed stdin so the remote evaluator + delayed children actually start, then
                    # kill ONLY the outer local ssh wrapper after 0.2s to simulate SSH disconnect!
                    in_b = kwargs.get("input_bytes") or b""
                    if b"sleep 5" in in_b:
                        if proc.stdin is not None:
                            proc.stdin.write(in_b)
                            proc.stdin.close()
                        time.sleep(0.2)
                        proc.kill()
                        proc.wait(timeout=2.0)
                        proc.stdout.close()
                        proc.stderr.close()
                        raise subprocess.TimeoutExpired(cmd="ssh", timeout=0.2)
                return orig_comm_bounded(proc, **kwargs)

            try:
                with (
                    sandbox_patch,
                    mock.patch.object(runner, "_utm_documents_dir", return_value=root / "utm_docs"),
                    mock.patch.object(runner, "utmctl", side_effect=_make_fake_utmctl(work)),
                    mock.patch.object(runner, "guest_http", return_value=b"png"),
                    mock.patch.object(runner, "capture_grader_screenshot", return_value=b"png"),
                    mock.patch.object(runner, "probe_guest_cdp", return_value=""),
                    mock.patch.object(runner, "eval_bash_spec", side_effect=fast_eval_bash_spec),
                    mock.patch.object(
                        runner, "_communicate_bounded", side_effect=simulated_host_timeout_comm
                    ),
                    mock.patch.object(runner.subprocess, "run", side_effect=fake_run),
                    mock.patch.object(runner.subprocess, "Popen", side_effect=fake_popen),
                ):
                    # Case A: Guest-side deadline (0.25s) terminates hanging upstream evaluator
                    # AND both its subshell and setsid-detached children before override runs.
                    # Override waits 0.6s (past the 0.65s child mutation window) and sees NO file!
                    ov_a = {
                        "evaluator": [
                            [
                                f"sleep 0.6; test -f {str(delayed_mut_guest)!r} && echo true || echo false",
                                100,
                            ]
                        ]
                    }
                    runner.run_single_trial(
                        upstream=upstream,
                        work=work,
                        runs_root=runs_root,
                        product="openjiuwen",
                        product_meta=product_meta,
                        profile=profile,
                        trial_spec={
                            "id": t_guest_to["id"],
                            "category": t_guest_to["category"],
                            "path": t_guest_to["path"],
                            "sha256": t_guest_to["sha256"],
                            "prompt": t_guest_to["prompt"],
                        },
                        ov=ov_a,
                        template_name="LiveStageMacArena",
                        adapter_cmd=str(noop_adapter),
                    )
                    self.assertFalse(delayed_mut_guest.exists())
                    rec_a = json.loads(
                        (runs_root / "openjiuwen" / t_guest_to["id"] / "result.json").read_bytes()
                    )
                    self.assertIsNone(rec_a["trial"]["upstream_score"])
                    self.assertEqual(rec_a["trial"]["score"], 0)

                    # Case B: Host-side SSH client times out first; out-of-band root cleanup kills
                    # surviving guest evaluator + detached children via LIVESTAGE_GRADER_TOKEN
                    # and verifies zero survivors before running override!
                    mode_state["mode"] = "host_ssh_timeout"
                    ov_b = {
                        "evaluator": [
                            [
                                f"sleep 0.6; test -f {str(delayed_mut_host)!r} && echo true || echo false",
                                100,
                            ]
                        ]
                    }
                    runner.run_single_trial(
                        upstream=upstream,
                        work=work,
                        runs_root=runs_root,
                        product="openjiuwen",
                        product_meta=product_meta,
                        profile=profile,
                        trial_spec={
                            "id": t_host_to["id"],
                            "category": t_host_to["category"],
                            "path": t_host_to["path"],
                            "sha256": t_host_to["sha256"],
                            "prompt": t_host_to["prompt"],
                        },
                        ov=ov_b,
                        template_name="LiveStageMacArena",
                        adapter_cmd=str(noop_adapter),
                    )
                    self.assertEqual(mode_state["cleanup_calls"], 1)
                    self.assertFalse(delayed_mut_host.exists())
                    rec_b = json.loads(
                        (runs_root / "openjiuwen" / t_host_to["id"] / "result.json").read_bytes()
                    )
                    self.assertIsNone(rec_b["trial"]["upstream_score"])
                    self.assertEqual(rec_b["trial"]["score"], 0)

                    # Case C: Timed-out upstream evaluator whose cleanup CANNOT be verified MUST
                    # fail the attempt (`post_action_failed`) and NEVER execute the override!
                    mode_state["mode"] = "unverified_cleanup"
                    ov_c = {
                        "evaluator": [
                            [
                                f"printf ran > {str(override_marker_unverified)!r}; echo true",
                                100,
                            ]
                        ]
                    }
                    with self.assertRaises(runner.GraderCleanupError):
                        runner.run_single_trial(
                            upstream=upstream,
                            work=work,
                            runs_root=runs_root,
                            product="openjiuwen",
                            product_meta=product_meta,
                            profile=profile,
                            trial_spec={
                                "id": t_unverified["id"],
                                "category": t_unverified["category"],
                                "path": t_unverified["path"],
                                "sha256": t_unverified["sha256"],
                                "prompt": t_unverified["prompt"],
                            },
                            ov=ov_c,
                            template_name="LiveStageMacArena",
                            adapter_cmd=str(noop_adapter),
                        )
                    self.assertEqual(mode_state["cleanup_calls"], 2)
                    self.assertFalse(override_marker_unverified.exists())
                    rec_c = json.loads(
                        (
                            runs_root / "openjiuwen" / t_unverified["id"] / "result.json"
                        ).read_bytes()
                    )
                    self.assertEqual(rec_c["status"], "post_action_failed")
                    self.assertNotIn("trial", rec_c)
                    self.assertTrue(
                        (
                            runs_root / "openjiuwen" / t_unverified["id"] / "attempt.json"
                        ).is_file()
                    )

                    # Clean up the surviving Case C processes via real out-of-band cleanup helper.
                    mode_state["mode"] = "host_ssh_timeout"
                    for p in list(grader_run.glob(".livestage-grader-*.sh")):
                        tok = p.stem.split(".livestage-grader-", 1)[-1]
                        runner._cleanup_timed_out_grader("192.0.2.10", work / "guest_key", tok)
            finally:
                grader_cwd.chmod(0o700)
                grader_bin.chmod(0o700)

    def test_symlinked_admin_ssh_dir_preserves_root_authorized_keys_in_quiesce_and_screenshot(self):
        import re

        runner = _load_runner()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            var_root = root / "var_root"
            var_root_ssh = var_root / ".ssh"
            var_root_ssh.mkdir(parents=True)
            expected_key = (
                "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGraderRootKey livestage-grader\n"
            )
            root_auth_keys = var_root_ssh / "authorized_keys"
            root_auth_keys.write_text(expected_key, encoding="utf-8")
            (var_root / ".livestage-baseline-pids").write_text("1\n", encoding="utf-8")
            (var_root / ".livestage-baseline-launchd.json").write_text("{}\n", encoding="utf-8")

            # Trial replaces /Users/admin/.ssh with a symlink pointing to /var/root/.ssh!
            admin_home = root / "Users_admin"
            admin_home.mkdir(parents=True)
            (admin_home / ".ssh").symlink_to(var_root_ssh)
            self.assertTrue((admin_home / ".ssh").is_symlink())
            self.assertEqual((admin_home / ".ssh").resolve(), var_root_ssh)

            etc_sshd_d = root / "etc_ssh_sshd_config_d"
            fake_bin = root / "fake_bin"
            fake_bin.mkdir()
            fake_shot = fake_bin / "screencapture"
            fake_shot.write_text(
                '#!/bin/sh\nshift\nprintf "PNGDATA" > "$1"\n',
                encoding="utf-8",
            )
            fake_shot.chmod(0o755)
            fake_ps = fake_bin / "ps"
            fake_ps.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_ps.chmod(0o755)
            fake_launchctl = fake_bin / "launchctl"
            fake_launchctl.write_text(
                '#!/bin/sh\nif [ "$1" = "asuser" ]; then shift 2; exec "$@"; fi\nexit 0\n',
                encoding="utf-8",
            )
            fake_launchctl.chmod(0o755)
            fake_crontab = fake_bin / "crontab"
            fake_crontab.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_crontab.chmod(0o755)

            grader_key = root / "grader_root_ed25519"
            grader_key.write_text("PRIVATE-ROOT-KEY", encoding="utf-8")
            guest_py = (
                "/usr/bin/python3" if Path("/usr/bin/python3").is_file() else sys.executable
            )

            def _map_guest_paths(script_txt: str) -> str:
                mapped = (
                    script_txt.replace("/etc/ssh/sshd_config.d", str(etc_sshd_d))
                    .replace("/var/root", str(var_root))
                    .replace("/Users/admin", str(admin_home))
                    .replace("/usr/sbin/screencapture", str(fake_shot))
                    .replace("/bin/launchctl", str(fake_launchctl))
                    .replace("/bin/ps", str(fake_ps))
                    .replace("/usr/bin/crontab", str(fake_crontab))
                    .replace(f"{runner.GRADER_BIN_DIR}/python3", guest_py)
                    .replace("/usr/bin/python3", guest_py)
                    .replace("/var/run/sshd.pid", str(root / "no_sshd.pid"))
                )
                mapped = re.sub(r'/usr/sbin/chown\s+root:wheel\s+"[^"]+"\s*&&\s*', "", mapped)
                return mapped.replace("$(/usr/bin/id -u admin)", str(os.getuid()))

            real_run = subprocess.run
            real_popen = subprocess.Popen
            seen_scripts: list[str] = []

            def fake_ssh_run(cmd, *args, **kwargs):
                if cmd and cmd[0] == "/usr/bin/ssh":
                    assert root_auth_keys.is_file(), "Root authorized_keys was deleted!"
                    raw_in = str(kwargs.get("input") or "")
                    seen_scripts.append(raw_in)
                    local_in = _map_guest_paths(raw_in)
                    return real_run(
                        ["/bin/sh", "-eu"],
                        input=local_in,
                        text=True,
                        capture_output=True,
                        check=bool(kwargs.get("check")),
                    )
                return real_run(cmd, *args, **kwargs)

            def fake_ssh_popen(cmd, *args, **kwargs):
                if cmd and cmd[0] == "/usr/bin/ssh":
                    assert root_auth_keys.is_file(), "Root authorized_keys was deleted before screenshot!"
                    remote_cmd = cmd[-1]
                    seen_scripts.append(remote_cmd)
                    local_cmd = _map_guest_paths(remote_cmd)
                    return real_popen(
                        ["/bin/sh", "-c", local_cmd],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                return real_popen(cmd, *args, **kwargs)

            with (
                mock.patch.object(runner.subprocess, "run", side_effect=fake_ssh_run),
                mock.patch.object(runner.subprocess, "Popen", side_effect=fake_ssh_popen),
            ):
                runner.quiesce_guest_trial("192.0.2.10", grader_key)
                shot_bytes = runner.capture_grader_screenshot("192.0.2.10", grader_key)

            self.assertEqual(shot_bytes, b"PNGDATA")
            self.assertEqual(len(seen_scripts), 2)
            for s in seen_scripts:
                self.assertNotIn("/Users/admin/.ssh", s)

            # Root authorized_keys MUST remain untouched despite /Users/admin/.ssh -> /var/root/.ssh!
            self.assertTrue(root_auth_keys.is_file())
            self.assertEqual(root_auth_keys.read_text(encoding="utf-8"), expected_key)

            # Root-owned sshd_config.d drop-in MUST exist and pass OpenSSH syntax validation.
            revoke_conf = etc_sshd_d / "00-livestage-revoke-admin.conf"
            self.assertTrue(revoke_conf.is_file())
            conf_text = revoke_conf.read_text(encoding="utf-8")
            self.assertIn("AllowUsers root", conf_text)
            self.assertIn("DenyUsers admin", conf_text)
            if Path("/usr/sbin/sshd").is_file() and Path("/usr/bin/ssh-keygen").is_file():
                hk = root / "test_host_ed25519"
                subprocess.run(
                    ["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(hk)],
                    check=True,
                )
                main_cfg = root / "sshd_config_test"
                main_cfg.write_text(
                    f"Include {etc_sshd_d}/*.conf\nPermitRootLogin prohibit-password\n",
                    encoding="utf-8",
                )
                chk = subprocess.run(
                    ["/usr/sbin/sshd", "-t", "-f", str(main_cfg), "-h", str(hk)],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(chk.returncode, 0, chk.stderr)

    def test_gateway_cleanup_on_init_failure_and_clone_deletion_failure_surfaces(self):
        import contextlib as ctxlib
        import socket

        runner = _load_runner()
        items = macarena.inventory()
        t_retry_ok, t_delete_fail, t_unreached = items[:3]

        # 1) _TrialGateway closes already-opened guest listeners if provider URL parsing or
        #    proxy binding fails mid-__init__.
        leaked_ports: list[int] = []
        orig_proxy = runner._TrialGateway._start_provider_proxy

        def failing_proxy(gw_self, provider_url, api_key):
            leaked_ports.extend(
                p for p in (gw_self.ssh_port, gw_self.http_port, gw_self.cdp_port) if p
            )
            return orig_proxy(gw_self, provider_url, api_key)

        with (
            mock.patch.object(runner._TrialGateway, "_start_provider_proxy", failing_proxy),
            self.assertRaisesRegex(ValueError, "Invalid model provider URL"),
        ):
            runner._TrialGateway(
                "127.0.0.1",
                allow_cdp=True,
                provider_url="ftp://invalid-provider.example/v1",
                api_key="secret",
                profile={
                    "model": "deepseek-v4.1-flash-1214",
                    "reasoning_effort": "high",
                    "max_turns": 60,
                    "timeout_s": 60,
                },
            )
        self.assertEqual(len(leaked_ports), 3)
        for port in leaked_ports:
            with self.assertRaises(OSError):
                with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                    pass

        # 2) Clone teardown retries transient `utmctl delete` errors under lock, and surfaces
        #    persistent deletion failures via `CloneCleanupError` (writing cleanup_failed.json
        #    and halting batch execution before creating another clone).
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
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            upstream = root / "upstream"
            for item_spec in items:
                tf = upstream / item_spec["path"]
                tf.parent.mkdir(parents=True, exist_ok=True)
                tf.write_text(
                    json.dumps(
                        {
                            "id": item_spec["id"],
                            "instruction": item_spec["prompt"],
                            "before_grading_delay_seconds": 0,
                            "evaluator": [["echo false", 100]],
                        }
                    ),
                    encoding="utf-8",
                )
            (upstream / "vm_files/server").mkdir(parents=True)
            (upstream / "vm_files/server/main.py").write_text("# stub\n", encoding="utf-8")

            work = root / "work"
            _write_valid_utm_template(work)
            (work / "guest_key").write_text("admin-key", encoding="utf-8")
            out_dir = root / "out"
            runs_root = out_dir / "runs"
            bin_dir = root / "bin"
            bin_dir.mkdir()
            ok_adapter = bin_dir / "ok_done.py"
            ok_adapter.write_text(
                "#!/usr/bin/env python3\n"
                "import json, pathlib, sys\n"
                "pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
                "    'status': 'completed', 'turns': 1, 'actions': 1,\n"
                "    'elapsed_ms': 25, 'input_tokens': 10, 'cache_read_tokens': 0, 'output_tokens': 5\n"
                "}))\n",
                encoding="utf-8",
            )
            ok_adapter.chmod(0o755)

            if not Path("/usr/bin/sandbox-exec").is_file():
                stub_sb = bin_dir / "stub-sandbox.sh"
                stub_sb.write_text('#!/bin/sh\nshift 2\nexec "$@"\n', encoding="utf-8")
                stub_sb.chmod(0o755)
                sandbox_patch = mock.patch.object(runner, "SANDBOX_EXEC", stub_sb)
            else:
                sandbox_patch = ctxlib.nullcontext()

            base_utm = _make_fake_utmctl(work)
            delete_state = {"mode": "transient_once", "delete_attempts": 0, "clone_creations": 0}

            def flaky_delete_utmctl(*args: str) -> str:
                if args[0] == "clone":
                    delete_state["clone_creations"] += 1
                if args[0] == "delete":
                    delete_state["delete_attempts"] += 1
                    if (
                        delete_state["mode"] == "transient_once"
                        and delete_state["delete_attempts"] == 1
                    ):
                        raise subprocess.CalledProcessError(1, ["utmctl", *args])
                    if delete_state["mode"] == "always_fail":
                        raise subprocess.CalledProcessError(1, ["utmctl", *args])
                return base_utm(*args)

            real_run = subprocess.run

            def fake_run(cmd, *args, **kwargs):
                if cmd and cmd[0] in ("/usr/bin/scp", "/usr/bin/ssh"):
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                return real_run(cmd, *args, **kwargs)

            def fake_grader_provision(ip, bootstrap_key, grader_dir, **_kw):
                gk = grader_dir / "grader_root_ed25519"
                gk.write_text("root-key", encoding="utf-8")
                return gk

            orig_destroy = runner._destroy_disposable_clone

            def fast_destroy(w, **kw):
                return orig_destroy(w, retries=2, retry_delay_s=0.01, **kw)

            with (
                sandbox_patch,
                mock.patch.object(runner, "_utm_documents_dir", return_value=root / "utm_docs"),
                mock.patch.object(runner, "utmctl", side_effect=flaky_delete_utmctl),
                mock.patch.object(runner, "_destroy_disposable_clone", side_effect=fast_destroy),
                mock.patch.object(
                    runner, "provision_grader_channel", side_effect=fake_grader_provision
                ),
                mock.patch.object(runner, "guest_http", return_value=b"png"),
                mock.patch.object(runner, "capture_grader_screenshot", return_value=b"png"),
                mock.patch.object(
                    runner,
                    "run_grader_bash",
                    return_value={"status": "success", "output": "false", "returncode": 0},
                ),
                mock.patch.object(runner, "probe_guest_cdp", return_value=""),
                mock.patch.object(runner.subprocess, "run", side_effect=fake_run),
            ):
                # 2a) Transient first-attempt delete failure retries and succeeds cleanly.
                runner.run_single_trial(
                    upstream=upstream,
                    work=work,
                    runs_root=runs_root,
                    product="openjiuwen",
                    product_meta=product_meta,
                    profile=profile,
                    trial_spec={
                        "id": t_retry_ok["id"],
                        "category": t_retry_ok["category"],
                        "path": t_retry_ok["path"],
                        "sha256": t_retry_ok["sha256"],
                        "prompt": t_retry_ok["prompt"],
                    },
                    ov=None,
                    template_name="LiveStageMacArena",
                    adapter_cmd=str(ok_adapter),
                )
                self.assertEqual(delete_state["delete_attempts"], 2)
                self.assertFalse(
                    (runs_root / "openjiuwen" / t_retry_ok["id"] / "cleanup_failed.json").exists()
                )

                # 2b) Persistent delete failure surfaces CloneCleanupError (even alongside a trial
                #     setup error), writes cleanup_failed.json, and halts main() before cloning t_unreached!
                delete_state["mode"] = "always_fail"
                delete_state["delete_attempts"] = 0
                delete_state["clone_creations"] = 0
                with (
                    mock.patch.object(
                        runner, "guest_http", side_effect=RuntimeError("setup screenshot failed")
                    ),
                    mock.patch.object(
                        runner.macarena,
                        "plan",
                        return_value={
                            "release": macarena.EDITION,
                            "revision": macarena.REVISION,
                            "tasks_verified": True,
                            "products": ["openjiuwen"],
                            "overrides": sorted(macarena.overrides()),
                            "trials": [
                                {
                                    "id": it["id"],
                                    "category": it["category"],
                                    "path": it["path"],
                                    "sha256": it["sha256"],
                                    "prompt": it["prompt"],
                                }
                                for it in items
                            ],
                        },
                    ),
                    mock.patch.object(
                        sys,
                        "argv",
                        [
                            "run.py",
                            str(upstream),
                            str(work),
                            str(out_dir),
                            "--product",
                            "openjiuwen",
                            "--product-name",
                            "openJiuwen",
                            "--product-revision",
                            product_meta["revision"],
                            "--adapter-cmd",
                            str(ok_adapter),
                            "--ids",
                            t_delete_fail["id"],
                            t_unreached["id"],
                        ],
                    ),
                    self.assertRaises(SystemExit) as exit_ctx,
                ):
                    runner.main()

                self.assertNotEqual(exit_ctx.exception.code, 0)
                # Batch aborted immediately on t_delete_fail without cloning t_unreached!
                self.assertEqual(delete_state["clone_creations"], 1)
                cleanup_receipt = (
                    runs_root / "openjiuwen" / t_delete_fail["id"] / "cleanup_failed.json"
                )
                self.assertTrue(cleanup_receipt.is_file())
                self.assertFalse((runs_root / "openjiuwen" / t_unreached["id"]).exists())

                # 2c) Restart after persistent deletion failure MUST fail closed on resume,
                #     even when guest_http/utmctl are healthy OR when selecting another task!
                delete_state["mode"] = "transient_once"
                delete_state["clone_creations"] = 0
                plan_fixture = {
                    "release": macarena.EDITION,
                    "revision": macarena.REVISION,
                    "source": macarena.SOURCE,
                    "tasks_verified": True,
                    "products": ["openjiuwen"],
                    "overrides": sorted(macarena.overrides()),
                    "trials": [
                        {
                            "id": it["id"],
                            "category": it["category"],
                            "path": it["path"],
                            "sha256": it["sha256"],
                            "prompt": it["prompt"],
                        }
                        for it in items
                    ],
                }
                for restart_ids in ([t_delete_fail["id"]], [t_unreached["id"]]):
                    with self.assertRaisesRegex(ValueError, "Unresolved disposable VM cleanup"):
                        macarena.pending(
                            plan_fixture,
                            runs_root,
                            "openjiuwen",
                            restart_ids,
                            profile=profile,
                            product_meta=product_meta,
                        )
                    with (
                        mock.patch.object(runner.macarena, "plan", return_value=plan_fixture),
                        mock.patch.object(
                            sys,
                            "argv",
                            [
                                "run.py",
                                str(upstream),
                                str(work),
                                str(out_dir),
                                "--product",
                                "openjiuwen",
                                "--adapter-cmd",
                                str(ok_adapter),
                                "--ids",
                                *restart_ids,
                            ],
                        ),
                        self.assertRaises(SystemExit) as restart_exit,
                    ):
                        runner.main()
                    self.assertNotEqual(restart_exit.exception.code, 0)
                    self.assertEqual(delete_state["clone_creations"], 0)

                # Even a completed cohort cannot be exported while cleanup_failed.json remains!
                for idx, it in enumerate(items):
                    _write_completed_trial(
                        runs_root,
                        "openjiuwen",
                        product_meta,
                        profile,
                        it,
                        score=1,
                        status="completed",
                        elapsed_ms=2000,
                        extra_tag=idx,
                    )
                (out_dir / "plan.json").write_text(json.dumps(plan_fixture), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "Unresolved disposable VM cleanup"):
                    macarena_results.export(out_dir)
                cleanup_receipt.unlink()

                # 2d) Symlinked task directory MUST be rejected offline by pending() and export().
                outside_task = root / "outside_task_dir"
                outside_task.mkdir()
                real_task_dir = runs_root / "openjiuwen" / t_retry_ok["id"]
                saved_real_dir = root / "saved_real_task"
                real_task_dir.rename(saved_real_dir)
                real_task_dir.symlink_to(outside_task)
                with self.assertRaisesRegex(ValueError, "symlinked task directory"):
                    macarena.pending(
                        plan_fixture,
                        runs_root,
                        "openjiuwen",
                        [t_retry_ok["id"]],
                        profile=profile,
                        product_meta=product_meta,
                    )
                with self.assertRaisesRegex(ValueError, "symlinked task directory"):
                    macarena_results.export(out_dir)
                real_task_dir.unlink()
                saved_real_dir.rename(real_task_dir)

                # 2e) utmctl('clone', ...) creating & registering the VM and then raising
                #     TimeoutExpired MUST still destroy the orphan clone and clear clone_in_progress!
                t_clone_timeout = items[4]
                (runs_root / "openjiuwen" / t_clone_timeout["id"] / "result.json").unlink()

                def timeout_after_clone_utmctl(*args: str) -> str:
                    if args[0] == "clone":
                        base_utm(*args)
                        raise subprocess.TimeoutExpired(["utmctl", *args], 60)
                    return base_utm(*args)

                with (
                    mock.patch.object(
                        runner, "utmctl", side_effect=timeout_after_clone_utmctl
                    ),
                    self.assertRaises(subprocess.TimeoutExpired),
                ):
                    runner.run_single_trial(
                        upstream=upstream,
                        work=work,
                        runs_root=runs_root,
                        product="openjiuwen",
                        product_meta=product_meta,
                        profile=profile,
                        trial_spec={
                            "id": t_clone_timeout["id"],
                            "category": t_clone_timeout["category"],
                            "path": t_clone_timeout["path"],
                            "sha256": t_clone_timeout["sha256"],
                            "prompt": t_clone_timeout["prompt"],
                        },
                        ov=None,
                        template_name="LiveStageMacArena",
                        adapter_cmd=str(ok_adapter),
                    )
                # Verify orphan clone was destroyed and clone_in_progress.json cleared!
                remaining_vms = runner.parse_utmctl_list(base_utm("list"))
                self.assertEqual(len(remaining_vms), 1)
                self.assertEqual(remaining_vms[0]["name"], "LiveStageMacArena")
                self.assertFalse(
                    (
                        runs_root / "openjiuwen" / t_clone_timeout["id"] / "clone_in_progress.json"
                    ).exists()
                )

                # Simulate hard SIGKILL mid-clone leaving clone_in_progress.json + registered VM:
                # offline pending() rejects it, and live reconcile_in_progress_clones cleans it up!
                orphan_name = "livestage-orphan-sigkill"
                tpl_uuid = remaining_vms[0]["uuid"]
                base_utm("clone", tpl_uuid, "--name", orphan_name)
                self.assertEqual(len(runner.parse_utmctl_list(base_utm("list"))), 2)
                in_prog_marker = (
                    runs_root / "openjiuwen" / t_clone_timeout["id"] / "clone_in_progress.json"
                )
                in_prog_marker.write_text(
                    json.dumps(
                        {
                            "release": macarena.EDITION,
                            "product": "openjiuwen",
                            "id": t_clone_timeout["id"],
                            "clone_name": orphan_name,
                            "expected_clone_bundle": str(upstream),
                        }
                    ),
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(ValueError, "Unresolved disposable VM cleanup"):
                    macarena.pending(
                        plan_fixture,
                        runs_root,
                        "openjiuwen",
                        [t_retry_ok["id"]],
                        profile=profile,
                        product_meta=product_meta,
                    )
                runner.reconcile_in_progress_clones(work, runs_root)
                self.assertFalse(in_prog_marker.exists())
                # Poisoned expected_clone_bundle pointing at upstream MUST NEVER delete upstream!
                self.assertTrue((upstream / "vm_files/server/main.py").is_file())
                self.assertEqual(len(runner.parse_utmctl_list(base_utm("list"))), 1)

                # Tampering with screenshot content, symlinking screenshots, or writing mismatched
                # top-level result status MUST fail closed in pending()!
                good_res_file = runs_root / "openjiuwen" / t_retry_ok["id"] / "result.json"
                orig_good_res = good_res_file.read_bytes()
                good_res_doc = json.loads(orig_good_res)
                good_shot_dir = runs_root / "openjiuwen" / t_retry_ok["id"] / good_res_doc["trace_dir"]
                orig_final_png = (good_shot_dir / "final.png").read_bytes()
                (good_shot_dir / "final.png").write_bytes(b"replaced-after-trial")
                with self.assertRaisesRegex(ValueError, "final_screenshot_sha256 mismatch"):
                    macarena.pending(
                        plan_fixture,
                        runs_root,
                        "openjiuwen",
                        [t_retry_ok["id"]],
                        profile=profile,
                        product_meta=product_meta,
                    )
                (good_shot_dir / "final.png").unlink()
                other_png = root / "external.png"
                other_png.write_bytes(orig_final_png)
                (good_shot_dir / "final.png").symlink_to(other_png)
                with self.assertRaisesRegex(ValueError, "Incomplete trial evidence"):
                    macarena.pending(
                        plan_fixture,
                        runs_root,
                        "openjiuwen",
                        [t_retry_ok["id"]],
                        profile=profile,
                        product_meta=product_meta,
                    )
                (good_shot_dir / "final.png").unlink()
                (good_shot_dir / "final.png").write_bytes(orig_final_png)

                for bad_top_status, err_pat in (
                    ("bogus_state", "Unknown MacArena result status"),
                    ("failed", "Top-level status"),
                ):
                    mut_res = json.loads(orig_good_res)
                    mut_res["status"] = bad_top_status
                    raw_mut = json.dumps(mut_res).encode("utf-8")
                    good_res_file.write_bytes(raw_mut)
                    (good_shot_dir / "result.json").write_bytes(raw_mut)
                    with self.assertRaisesRegex(ValueError, err_pat):
                        macarena.pending(
                            plan_fixture,
                            runs_root,
                            "openjiuwen",
                            [t_retry_ok["id"]],
                            profile=profile,
                            product_meta=product_meta,
                        )
                good_res_file.write_bytes(orig_good_res)
                (good_shot_dir / "result.json").write_bytes(orig_good_res)

    def test_prompt_manifest_binding_and_runner_authenticated_trace_uniqueness(self):
        import contextlib as ctxlib
        import http.server
        import threading

        runner = _load_runner()
        items = macarena.inventory()
        first, second = items[0], items[1]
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
                    prompt=item["prompt"],
                )
                for item in items
            ],
        )

        class MockProvider(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    _ = self.rfile.read(n)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(
                    b'{"id":"cmpl-1","choices":[{"message":{"role":"assistant","content":"ok"}}]}'
                )

        prov_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockProvider)
        prov_port = int(prov_srv.server_address[1])
        threading.Thread(target=prov_srv.serve_forever, daemon=True).start()

        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                upstream = root / "upstream"
                for target in (first, second):
                    tf = upstream / target["path"]
                    tf.parent.mkdir(parents=True, exist_ok=True)
                    tf.write_text(
                        json.dumps(
                            {
                                "id": target["id"],
                                "instruction": target["prompt"],
                                "before_grading_delay_seconds": 0,
                                "evaluator": [["echo true", 100]],
                            }
                        ),
                        encoding="utf-8",
                    )
                (upstream / "vm_files/server").mkdir(parents=True)
                (upstream / "vm_files/server/main.py").write_text("# stub\n", encoding="utf-8")

                work = root / "work"
                _write_valid_utm_template(work)
                (work / "guest_key").write_text("admin-key", encoding="utf-8")
                out_dir = root / "out"
                runs_root = out_dir / "runs"
                bin_dir = root / "bin"
                bin_dir.mkdir()

                # Adapter sends a valid profile-bound inference call, then writes byte-identical
                # JSON across every task AND attempts to spoof product / task_id / trial_token;
                # runner MUST overwrite them so trace digests never collide across tasks.
                const_adapter = bin_dir / "constant_output.py"
                const_adapter.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, os, pathlib, sys, urllib.request\n"
                    "req = json.loads(pathlib.Path(sys.argv[1]).read_text())\n"
                    "opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
                    "body = json.dumps({'model': req['model'], 'reasoning_effort': req['reasoning_effort'], 'messages': []}).encode()\n"
                    "r = urllib.request.Request(os.environ['OPENAI_BASE_URL'] + '/chat/completions', data=body, headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + os.environ['OPENAI_API_KEY']}, method='POST')\n"
                    "assert opener.open(r, timeout=5).status == 200\n"
                    "pathlib.Path(sys.argv[2]).write_text(\n"
                    '    \'{"product":"spoofed","task_id":"spoofed","trial_token":"fixed-nonce",\'\n'
                    '    \'"status":"completed","turns":1,"actions":1,"elapsed_ms":40,\'\n'
                    '    \'"input_tokens":10,"cache_read_tokens":0,"output_tokens":5}\'\n'
                    ")\n",
                    encoding="utf-8",
                )
                const_adapter.chmod(0o755)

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

                def fake_grader_provision(ip, bootstrap_key, grader_dir, **_kw):
                    gk = grader_dir / "grader_root_ed25519"
                    gk.write_text("root-key", encoding="utf-8")
                    return gk

                by_id = {t["id"]: t for t in plan_data["trials"]}
                with (
                    sandbox_patch,
                    mock.patch.object(runner, "_resolve_provider_ip", return_value="127.0.0.1"),
                    mock.patch.dict(
                        os.environ,
                        {"LIVESTAGE_MODEL_BASE_URL": f"http://mock-provider.example:{prov_port}/v1"},
                    ),
                    mock.patch.object(runner, "_utm_documents_dir", return_value=root / "utm_docs"),
                    mock.patch.object(runner, "utmctl", side_effect=_make_fake_utmctl(work)),
                    mock.patch.object(
                        runner, "provision_grader_channel", side_effect=fake_grader_provision
                    ),
                    mock.patch.object(runner, "guest_http", return_value=b"png"),
                    mock.patch.object(runner, "capture_grader_screenshot", return_value=b"png"),
                    mock.patch.object(
                        runner,
                        "run_grader_bash",
                        return_value={"status": "success", "output": "true", "returncode": 0},
                    ),
                    mock.patch.object(runner, "probe_guest_cdp", return_value=""),
                    mock.patch.object(runner.subprocess, "run", side_effect=fake_run),
                ):
                    for uid in (first["id"], second["id"]):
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
                            adapter_cmd=str(const_adapter),
                        )

                rec1 = json.loads(
                    (runs_root / "openjiuwen" / first["id"] / "result.json").read_bytes()
                )
                rec2 = json.loads(
                    (runs_root / "openjiuwen" / second["id"] / "result.json").read_bytes()
                )
                self.assertNotEqual(rec1["trial"]["trace"], rec2["trial"]["trace"])
                ev1 = json.loads(
                    (
                        runs_root
                        / "openjiuwen"
                        / first["id"]
                        / rec1["trace_dir"]
                        / "agent_result.json"
                    ).read_bytes()
                )
                ev2 = json.loads(
                    (
                        runs_root
                        / "openjiuwen"
                        / second["id"]
                        / rec2["trace_dir"]
                        / "agent_result.json"
                    ).read_bytes()
                )
                self.assertEqual(ev1["product"], "openjiuwen")
                self.assertEqual(ev1["task_id"], first["id"])
                self.assertNotEqual(ev1["trial_token"], "fixed-nonce")
                self.assertNotEqual(ev1["trial_token"], ev2["trial_token"])
                self.assertEqual(
                    macarena.pending(
                        plan_data,
                        runs_root,
                        "openjiuwen",
                        [first["id"], second["id"]],
                        profile=profile,
                        product_meta=product_meta,
                        require_proxy=True,
                    ),
                    [],
                )

                # Fill remaining 47 tasks and verify full export succeeds with canonical prompts.
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / "profile.json").write_text(json.dumps(profile), encoding="utf-8")
                (out_dir / "products.json").write_text(
                    json.dumps({"openjiuwen": product_meta}), encoding="utf-8"
                )
                (out_dir / "plan.json").write_text(json.dumps(plan_data), encoding="utf-8")
                for idx, item in enumerate(items[2:], start=2):
                    _write_completed_trial(
                        runs_root,
                        "openjiuwen",
                        product_meta,
                        profile,
                        item,
                        score=1,
                        status="completed",
                        elapsed_ms=4000,
                        extra_tag=idx,
                    )
                exported = macarena_results.export(out_dir)
                self.assertEqual(exported["rows"][0]["prompt"], first["prompt"])

                # 1) Tampering with prompt in plan.json MUST fail closed in both pending() and export().
                tampered_plan = json.loads(json.dumps(plan_data))
                tampered_plan["trials"][0]["prompt"] = "Tampered instruction in plan.json"
                with self.assertRaisesRegex(ValueError, "Plan inventory differs"):
                    macarena.pending(
                        tampered_plan,
                        runs_root,
                        "openjiuwen",
                        [first["id"]],
                        profile=profile,
                        product_meta=product_meta,
                    )
                (out_dir / "plan.json").write_text(json.dumps(tampered_plan), encoding="utf-8")
                with self.assertRaisesRegex(
                    ValueError, "Plan inventory differs|Plan prompt differs"
                ):
                    macarena_results.export(out_dir)
                (out_dir / "plan.json").write_text(json.dumps(plan_data), encoding="utf-8")

                # 2) Tampering with instruction in adapter_request.json MUST fail closed in pending().
                req1_path = (
                    runs_root
                    / "openjiuwen"
                    / first["id"]
                    / rec1["trace_dir"]
                    / "adapter_request.json"
                )
                orig_req1 = req1_path.read_bytes()
                bad_req1 = json.loads(orig_req1)
                bad_req1["instruction"] = "Modified instruction in adapter_request"
                req1_path.write_text(json.dumps(bad_req1), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "Adapter request differs"):
                    macarena.pending(
                        plan_data,
                        runs_root,
                        "openjiuwen",
                        [first["id"]],
                        profile=profile,
                        product_meta=product_meta,
                    )
                req1_path.write_bytes(orig_req1)

                # 3) Swapping agent_result.json (+ trace digest) from task 1 into task 2 MUST fail closed.
                ev1_bytes = (
                    runs_root
                    / "openjiuwen"
                    / first["id"]
                    / rec1["trace_dir"]
                    / "agent_result.json"
                ).read_bytes()
                (
                    runs_root
                    / "openjiuwen"
                    / second["id"]
                    / rec2["trace_dir"]
                    / "agent_result.json"
                ).write_bytes(ev1_bytes)
                swapped_rec2 = json.loads(json.dumps(rec2))
                swapped_rec2["trial"]["trace"] = rec1["trial"]["trace"]
                swapped_bytes = json.dumps(swapped_rec2).encode("utf-8")
                (runs_root / "openjiuwen" / second["id"] / "result.json").write_bytes(
                    swapped_bytes
                )
                (
                    runs_root / "openjiuwen" / second["id"] / rec2["trace_dir"] / "result.json"
                ).write_bytes(swapped_bytes)
                with self.assertRaisesRegex(ValueError, "task_id binding mismatch"):
                    macarena.pending(
                        plan_data,
                        runs_root,
                        "openjiuwen",
                        [second["id"]],
                        profile=profile,
                        product_meta=product_meta,
                    )
        finally:
            prov_srv.shutdown()
            prov_srv.server_close()

    def test_provider_proxy_enforces_profile_model_and_effort_and_reconciles_offline(self):
        import contextlib as ctxlib
        import http.server
        import threading

        runner = _load_runner()
        items = macarena.inventory()
        t_wrong_model, t_wrong_effort, t_zero_calls, t_good = items[:4]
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
                    prompt=item["prompt"],
                )
                for item in items
            ],
        )

        upstream_received: list[dict] = []

        class UpstreamLLM(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b"{}"
                upstream_received.append(json.loads(body))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                if self.path.endswith("/responses"):
                    self.wfile.write(
                        b'{"id":"resp-ok","output":[{"type":"message","role":"assistant","content":[]}]}'
                    )
                else:
                    self.wfile.write(
                        b'{"id":"cmpl-ok","choices":[{"message":{"role":"assistant","content":"ok"}}]}'
                    )

        up_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), UpstreamLLM)
        up_port = int(up_srv.server_address[1])
        threading.Thread(target=up_srv.serve_forever, daemon=True).start()

        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                upstream = root / "upstream"
                for target in items:
                    tf = upstream / target["path"]
                    tf.parent.mkdir(parents=True, exist_ok=True)
                    tf.write_text(
                        json.dumps(
                            {
                                "id": target["id"],
                                "instruction": target["prompt"],
                                "before_grading_delay_seconds": 0,
                                "evaluator": [["echo true", 100]],
                            }
                        ),
                        encoding="utf-8",
                    )
                (upstream / "vm_files/server").mkdir(parents=True)
                (upstream / "vm_files/server/main.py").write_text("# stub\n", encoding="utf-8")

                work = root / "work"
                _write_valid_utm_template(work)
                (work / "guest_key").write_text("admin-key", encoding="utf-8")
                out_dir = root / "out"
                runs_root = out_dir / "runs"
                bin_dir = root / "bin"
                bin_dir.mkdir()

                # 1) Adapter retains its own default model ('gpt-4.1') instead of req['model'].
                wrong_model_adapter = bin_dir / "wrong_model.py"
                wrong_model_adapter.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, os, pathlib, sys, urllib.error, urllib.request\n"
                    "opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
                    "body = json.dumps({'model': 'gpt-4.1', 'reasoning_effort': 'high', 'messages': []}).encode()\n"
                    "r = urllib.request.Request(os.environ['OPENAI_BASE_URL'] + '/chat/completions', data=body, headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + os.environ['OPENAI_API_KEY']}, method='POST')\n"
                    "code = 0\n"
                    "try:\n"
                    "    opener.open(r, timeout=5)\n"
                    "except urllib.error.HTTPError as exc:\n"
                    "    code = exc.code\n"
                    "assert code == 422, f'Expected 422, got {code}'\n"
                    "pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
                    "    'status': 'completed', 'turns': 1, 'actions': 1,\n"
                    "    'elapsed_ms': 30, 'input_tokens': 10, 'cache_read_tokens': 0, 'output_tokens': 5\n"
                    "}))\n",
                    encoding="utf-8",
                )
                wrong_model_adapter.chmod(0o755)

                # 2) Adapter uses right model but wrong/omitted/conflicting reasoning_effort.
                wrong_effort_adapter = bin_dir / "wrong_effort.py"
                wrong_effort_adapter.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, os, pathlib, sys, urllib.error, urllib.request\n"
                    "opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
                    "bad_bodies = [\n"
                    "    {'model': 'deepseek-v4.1-flash-1214', 'reasoning_effort': 'low', 'messages': []},\n"
                    "    {'model': 'deepseek-v4.1-flash-1214', 'messages': []},\n"
                    "    {'model': 'deepseek-v4.1-flash-1214', 'reasoning': {'effort': 'medium'}, 'input': 'x'},\n"
                    "    {'model': 'deepseek-v4.1-flash-1214', 'reasoning_effort': 'high', 'thinking': {'type': 'disabled'}, 'messages': []},\n"
                    "]\n"
                    "for payload in bad_bodies:\n"
                    "    r = urllib.request.Request(os.environ['OPENAI_BASE_URL'] + '/chat/completions', data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + os.environ['OPENAI_API_KEY']}, method='POST')\n"
                    "    try:\n"
                    "        opener.open(r, timeout=5)\n"
                    "        raise AssertionError('Expected 422')\n"
                    "    except urllib.error.HTTPError as exc:\n"
                    "        assert exc.code == 422, exc.code\n"
                    "pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
                    "    'status': 'completed', 'turns': 1, 'actions': 1,\n"
                    "    'elapsed_ms': 30, 'input_tokens': 10, 'cache_read_tokens': 0, 'output_tokens': 5\n"
                    "}))\n",
                    encoding="utf-8",
                )
                wrong_effort_adapter.chmod(0o755)

                # 3) Adapter skips the provider proxy altogether while claiming completion/tokens.
                zero_calls_adapter = bin_dir / "zero_calls.py"
                zero_calls_adapter.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, pathlib, sys\n"
                    "pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
                    "    'status': 'completed', 'turns': 1, 'actions': 1,\n"
                    "    'elapsed_ms': 30, 'input_tokens': 10, 'cache_read_tokens': 0, 'output_tokens': 5\n"
                    "}))\n",
                    encoding="utf-8",
                )
                zero_calls_adapter.chmod(0o755)

                # 4) Compliant adapter using configured model and reasoning.effort.
                good_adapter = bin_dir / "good_profile.py"
                good_adapter.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, os, pathlib, sys, urllib.request\n"
                    "req = json.loads(pathlib.Path(sys.argv[1]).read_text())\n"
                    "opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
                    "body = json.dumps({'model': req['model'], 'reasoning': {'effort': req['reasoning_effort']}, 'input': 'go'}).encode()\n"
                    "r = urllib.request.Request(os.environ['OPENAI_BASE_URL'] + '/responses', data=body, headers={'Content-Type': 'application/json', 'X-API-Key': os.environ['ANTHROPIC_API_KEY']}, method='POST')\n"
                    "assert opener.open(r, timeout=5).status == 200\n"
                    "pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
                    "    'status': 'completed', 'turns': 1, 'actions': 1,\n"
                    "    'elapsed_ms': 30, 'input_tokens': 10, 'cache_read_tokens': 0, 'output_tokens': 5\n"
                    "}))\n",
                    encoding="utf-8",
                )
                good_adapter.chmod(0o755)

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

                def fake_grader_provision(ip, bootstrap_key, grader_dir, **_kw):
                    gk = grader_dir / "grader_root_ed25519"
                    gk.write_text("root-key", encoding="utf-8")
                    return gk

                by_id = {t["id"]: t for t in plan_data["trials"]}
                with (
                    sandbox_patch,
                    mock.patch.object(runner, "_resolve_provider_ip", return_value="127.0.0.1"),
                    mock.patch.dict(
                        os.environ,
                        {"LIVESTAGE_MODEL_BASE_URL": f"http://mock-provider.example:{up_port}/v1"},
                    ),
                    mock.patch.object(runner, "_utm_documents_dir", return_value=root / "utm_docs"),
                    mock.patch.object(runner, "utmctl", side_effect=_make_fake_utmctl(work)),
                    mock.patch.object(
                        runner, "provision_grader_channel", side_effect=fake_grader_provision
                    ),
                    mock.patch.object(runner, "guest_http", return_value=b"png"),
                    mock.patch.object(runner, "capture_grader_screenshot", return_value=b"png"),
                    mock.patch.object(
                        runner,
                        "run_grader_bash",
                        return_value={"status": "success", "output": "true", "returncode": 0},
                    ),
                    mock.patch.object(runner, "probe_guest_cdp", return_value=""),
                    mock.patch.object(runner.subprocess, "run", side_effect=fake_run),
                ):
                    for uid, script in (
                        (t_wrong_model["id"], wrong_model_adapter),
                        (t_wrong_effort["id"], wrong_effort_adapter),
                        (t_zero_calls["id"], zero_calls_adapter),
                        (t_good["id"], good_adapter),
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

                # Upstream ONLY received the 1 compliant request from t_good (zero mismatched ones)!
                self.assertEqual(len(upstream_received), 1)
                self.assertEqual(upstream_received[0]["model"], "deepseek-v4.1-flash-1214")
                self.assertEqual(upstream_received[0]["reasoning"]["effort"], "high")

                # All three profile-violating trials received score=0 and status='failed' even
                # though the guest evaluator returned 'true' and the adapters wrote 'completed'.
                # Resume preserves them as terminal zero-credit failures (todo == []), while any
                # attempt to forge status='completed' or score=1 fails closed!
                for bad_uid in (
                    t_wrong_model["id"],
                    t_wrong_effort["id"],
                    t_zero_calls["id"],
                ):
                    bad_file = runs_root / "openjiuwen" / bad_uid / "result.json"
                    orig_bad_bytes = bad_file.read_bytes()
                    bad_rec = json.loads(orig_bad_bytes)
                    self.assertEqual(bad_rec["trial"]["score"], 0)
                    self.assertEqual(bad_rec["trial"]["upstream_score"], 0)
                    self.assertEqual(bad_rec["trial"]["status"], "failed")
                    self.assertEqual(
                        macarena.pending(
                            plan_data,
                            runs_root,
                            "openjiuwen",
                            [bad_uid],
                            profile=profile,
                            product_meta=product_meta,
                            require_proxy=True,
                        ),
                        [],
                    )
                    bad_tdir = runs_root / "openjiuwen" / bad_uid / bad_rec["trace_dir"]
                    orig_ev_bytes = (bad_tdir / "agent_result.json").read_bytes()
                    forged_ev = json.loads(orig_ev_bytes)
                    forged_ev["status"] = "completed"
                    forged_ev_raw = json.dumps(forged_ev).encode("utf-8")
                    (bad_tdir / "agent_result.json").write_bytes(forged_ev_raw)
                    forged_rec = json.loads(orig_bad_bytes)
                    forged_rec["status"] = "completed"
                    forged_rec["trial"]["status"] = "completed"
                    forged_rec["trial"]["score"] = 1
                    forged_rec["trial"]["trace"] = hashlib.sha256(forged_ev_raw).hexdigest()
                    forged_rec_raw = json.dumps(forged_rec).encode("utf-8")
                    bad_file.write_bytes(forged_rec_raw)
                    (bad_tdir / "result.json").write_bytes(forged_rec_raw)
                    with self.assertRaisesRegex(
                        ValueError, "cannot claim completion|without verified provider requests"
                    ):
                        macarena.pending(
                            plan_data,
                            runs_root,
                            "openjiuwen",
                            [bad_uid],
                            profile=profile,
                            product_meta=product_meta,
                            require_proxy=True,
                        )
                    (bad_tdir / "agent_result.json").write_bytes(orig_ev_bytes)
                    (bad_tdir / "result.json").write_bytes(orig_bad_bytes)
                    bad_file.write_bytes(orig_bad_bytes)

                # Compliant trial passes both live grading and offline reconciliation.
                good_rec = json.loads(
                    (runs_root / "openjiuwen" / t_good["id"] / "result.json").read_bytes()
                )
                self.assertEqual(good_rec["trial"]["score"], 1)
                self.assertEqual(good_rec["trial"]["status"], "completed")
                self.assertEqual(
                    macarena.pending(
                        plan_data,
                        runs_root,
                        "openjiuwen",
                        [t_good["id"]],
                        profile=profile,
                        product_meta=product_meta,
                        require_proxy=True,
                    ),
                    [],
                )

                # Even if someone rewrites provider_requests.json + agent_result.json + result.json
                # hashes offline so an accepted entry used 'low' effort, export/pending fails closed!
                good_tdir = runs_root / "openjiuwen" / t_good["id"] / good_rec["trace_dir"]
                forged_prov = json.loads((good_tdir / "provider_requests.json").read_bytes())
                forged_prov["requests"][0]["reasoning_effort"] = "low"
                forged_prov_bytes = json.dumps(forged_prov).encode("utf-8")
                (good_tdir / "provider_requests.json").write_bytes(forged_prov_bytes)
                forged_ev = json.loads((good_tdir / "agent_result.json").read_bytes())
                forged_ev["provider_requests_sha256"] = hashlib.sha256(
                    forged_prov_bytes
                ).hexdigest()
                forged_ev_bytes = json.dumps(forged_ev).encode("utf-8")
                (good_tdir / "agent_result.json").write_bytes(forged_ev_bytes)
                good_rec["trial"]["trace"] = hashlib.sha256(forged_ev_bytes).hexdigest()
                forged_rec_bytes = json.dumps(good_rec).encode("utf-8")
                (good_tdir / "result.json").write_bytes(forged_rec_bytes)
                (runs_root / "openjiuwen" / t_good["id"] / "result.json").write_bytes(
                    forged_rec_bytes
                )
                with self.assertRaisesRegex(ValueError, "violates profile"):
                    macarena.pending(
                        plan_data,
                        runs_root,
                        "openjiuwen",
                        [t_good["id"]],
                        profile=profile,
                        product_meta=product_meta,
                        require_proxy=True,
                    )

                # Oversized invalid model strings and repeated rejected requests MUST be bounded
                # by MAX_PROVIDER_REQUESTS without unbounded memory or evidence growth.
                with (
                    mock.patch.object(runner, "MAX_PROVIDER_REQUESTS", 3),
                    mock.patch.object(runner, "_resolve_provider_ip", return_value="127.0.0.1"),
                ):
                    cap_gw = runner._TrialGateway(
                        "127.0.0.1",
                        allow_cdp=False,
                        provider_url=f"http://mock-provider.example:{up_port}/v1",
                        api_key="k",
                        profile=profile,
                        timeout_s=60,
                    )
                    try:
                        assert cap_gw.api_port is not None
                        huge_model = "M" * 65536
                        for _ in range(6):
                            req_u = runner.urllib.request.Request(
                                f"http://127.0.0.1:{cap_gw.api_port}/v1/chat/completions",
                                data=json.dumps(
                                    {"model": huge_model, "reasoning_effort": "high"}
                                ).encode("utf-8"),
                                headers={
                                    "Content-Type": "application/json",
                                    "Authorization": f"Bearer {cap_gw.proxy_auth_token}",
                                },
                                method="POST",
                            )
                            with self.assertRaises(runner.urllib.error.HTTPError) as he:
                                runner._NO_PROXY.open(req_u, timeout=5)
                            self.assertEqual(he.exception.code, 422)
                        cap_ev = cap_gw.export_provider_evidence(
                            product="openjiuwen",
                            task_id=t_good["id"],
                            trial_token="cap-tok",
                            expected_model=profile["model"],
                            expected_reasoning_effort=profile["reasoning_effort"],
                        )
                        self.assertEqual(cap_ev["accepted_count"], 0)
                        self.assertEqual(cap_ev["rejected_count"], 6)
                        self.assertEqual(cap_ev["truncated_rejected_count"], 3)
                        self.assertEqual(len(cap_ev["requests"]), 3)
                        self.assertEqual(len(cap_ev["requests"][0]["model"]), 128)
                    finally:
                        cap_gw.close()
        finally:
            up_srv.shutdown()
            up_srv.server_close()

    def test_provider_proxy_rejects_bad_endpoints_non2xx_and_invalid_responses(self):
        import contextlib as ctxlib
        import http.server
        import threading

        runner = _load_runner()
        items = macarena.inventory()
        (
            t_bad_path,
            t_http_401,
            t_http_500,
            t_fake_200,
            t_err_200,
            t_bad_sse,
            t_good_sse,
        ) = items[:7]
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
                    prompt=item["prompt"],
                )
                for item in items
            ],
        )

        upstream_paths: list[str] = []
        mode = {"kind": "ok_sse"}

        class ControlledProvider(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    _ = self.rfile.read(n)
                upstream_paths.append(self.path)
                cur = mode["kind"]
                if cur == "http_401":
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"error":{"message":"invalid api key"}}')
                elif cur == "http_500":
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"error":{"message":"internal error"}}')
                elif cur == "fake_200":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"id":"not-an-inference-payload"}')
                elif cur == "err_200":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(
                        b'{"error":{"message":"quota exceeded"},"choices":[{"message":{"role":"assistant"}}]}'
                    )
                elif cur == "bad_sse":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    # Missing finish_reason / [DONE] terminal marker.
                    self.wfile.write(
                        b'data: {"choices":[{"delta":{"role":"assistant","content":"hi"}}]}\n\n'
                    )
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(
                        b'data: {"choices":[{"delta":{"role":"assistant","content":"hi"},"finish_reason":null}]}\n\n'
                        b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                        b'data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":2}}\n\n'
                        b"data: [DONE]\n\n"
                    )

        prov_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ControlledProvider)
        prov_port = int(prov_srv.server_address[1])
        threading.Thread(target=prov_srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                upstream = root / "upstream"
                for target in items[:7]:
                    tf = upstream / target["path"]
                    tf.parent.mkdir(parents=True, exist_ok=True)
                    tf.write_text(
                        json.dumps(
                            {
                                "id": target["id"],
                                "instruction": target["prompt"],
                                "before_grading_delay_seconds": 0,
                                "evaluator": [["echo true", 100]],
                            }
                        ),
                        encoding="utf-8",
                    )
                (upstream / "vm_files/server").mkdir(parents=True)
                (upstream / "vm_files/server/main.py").write_text("# stub\n", encoding="utf-8")

                work = root / "work"
                _write_valid_utm_template(work)
                (work / "guest_key").write_text("admin-key", encoding="utf-8")
                runs_root = root / "out/runs"
                bin_dir = root / "bin"
                bin_dir.mkdir()

                def make_adapter(name: str, subpath: str) -> Path:
                    p = bin_dir / name
                    p.write_text(
                        "#!/usr/bin/env python3\n"
                        "import json, os, pathlib, sys, urllib.error, urllib.request\n"
                        "req = json.loads(pathlib.Path(sys.argv[1]).read_text())\n"
                        "opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
                        "body = json.dumps({'model': req['model'], 'reasoning_effort': req['reasoning_effort'], 'messages': [{'role':'user','content':'hi'}]}).encode()\n"
                        f"r = urllib.request.Request(os.environ['OPENAI_BASE_URL'] + {subpath!r}, data=body, headers={{'Content-Type': 'application/json', 'Authorization': 'Bearer ' + os.environ['OPENAI_API_KEY']}}, method='POST')\n"
                        "try:\n"
                        "    opener.open(r, timeout=5).read()\n"
                        "except urllib.error.HTTPError:\n"
                        "    pass\n"
                        "# Fabricate completed output even if provider failed!\n"
                        "pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
                        "    'status': 'completed', 'turns': 1, 'actions': 1,\n"
                        "    'elapsed_ms': 30, 'input_tokens': 10, 'cache_read_tokens': 0, 'output_tokens': 5\n"
                        "}))\n",
                        encoding="utf-8",
                    )
                    p.chmod(0o755)
                    return p

                bad_path_adapter = make_adapter("bad_path.py", "/nonexistent")
                chat_adapter = make_adapter("chat_call.py", "/chat/completions")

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

                def fake_grader_provision(ip, bootstrap_key, grader_dir, **_kw):
                    gk = grader_dir / "grader_root_ed25519"
                    gk.write_text("root-key", encoding="utf-8")
                    return gk

                by_id = {t["id"]: t for t in plan_data["trials"]}
                with (
                    sandbox_patch,
                    mock.patch.object(runner, "_resolve_provider_ip", return_value="127.0.0.1"),
                    mock.patch.dict(
                        os.environ,
                        {"LIVESTAGE_MODEL_BASE_URL": f"http://mock-provider.example:{prov_port}/v1"},
                    ),
                    mock.patch.object(runner, "_utm_documents_dir", return_value=root / "utm_docs"),
                    mock.patch.object(runner, "utmctl", side_effect=_make_fake_utmctl(work)),
                    mock.patch.object(
                        runner, "provision_grader_channel", side_effect=fake_grader_provision
                    ),
                    mock.patch.object(runner, "guest_http", return_value=b"png"),
                    mock.patch.object(runner, "capture_grader_screenshot", return_value=b"png"),
                    mock.patch.object(
                        runner,
                        "run_grader_bash",
                        return_value={"status": "success", "output": "true", "returncode": 0},
                    ),
                    mock.patch.object(runner, "probe_guest_cdp", return_value=""),
                    mock.patch.object(runner.subprocess, "run", side_effect=fake_run),
                ):
                    for uid, m_kind, script in (
                        (t_bad_path["id"], "ok_sse", bad_path_adapter),
                        (t_http_401["id"], "http_401", chat_adapter),
                        (t_http_500["id"], "http_500", chat_adapter),
                        (t_fake_200["id"], "fake_200", chat_adapter),
                        (t_err_200["id"], "err_200", chat_adapter),
                        (t_bad_sse["id"], "bad_sse", chat_adapter),
                        (t_good_sse["id"], "ok_sse", chat_adapter),
                    ):
                        mode["kind"] = m_kind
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

                # /v1/nonexistent was blocked at gateway with 403 and NEVER reached upstream!
                self.assertNotIn("/v1/nonexistent", upstream_paths)

                # Every invalid endpoint / non-200 / malformed-200 / incomplete-SSE run MUST get
                # score=0, status='failed', accepted_count=0! Disallowed path is a profile
                # violation (rejected_count=1), while upstream errors on valid profile requests
                # record upstream_error_count=1 without false rejected_count inflation.
                for bad_t, exp_rej, exp_up_err in (
                    (t_bad_path, 1, 0),
                    (t_http_401, 0, 1),
                    (t_http_500, 0, 1),
                    (t_fake_200, 0, 1),
                    (t_err_200, 0, 1),
                    (t_bad_sse, 0, 1),
                ):
                    rec = json.loads(
                        (runs_root / "openjiuwen" / bad_t["id"] / "result.json").read_bytes()
                    )
                    self.assertEqual(rec["status"], "failed", bad_t["id"])
                    self.assertEqual(rec["trial"]["status"], "failed", bad_t["id"])
                    self.assertEqual(rec["trial"]["score"], 0, bad_t["id"])
                    self.assertEqual(rec["trial"]["upstream_score"], 0, bad_t["id"])
                    pdoc = json.loads(
                        (
                            runs_root
                            / "openjiuwen"
                            / bad_t["id"]
                            / rec["trace_dir"]
                            / "provider_requests.json"
                        ).read_bytes()
                    )
                    self.assertEqual(pdoc["accepted_count"], 0, bad_t["id"])
                    self.assertEqual(pdoc["rejected_count"], exp_rej, bad_t["id"])
                    self.assertEqual(pdoc["upstream_error_count"], exp_up_err, bad_t["id"])
                    self.assertFalse(pdoc["requests"][0]["accepted"], bad_t["id"])
                    self.assertEqual(
                        pdoc["requests"][0]["violation"], exp_rej == 1, bad_t["id"]
                    )
                    self.assertFalse(pdoc["requests"][0]["response_valid"], bad_t["id"])
                    self.assertEqual(
                        macarena.pending(
                            plan_data,
                            runs_root,
                            "openjiuwen",
                            [bad_t["id"]],
                            profile=profile,
                            product_meta=product_meta,
                            require_proxy=True,
                        ),
                        [],
                    )

                # Valid complete SSE stream passes with score=1, accepted_count=1, rejected_count=0.
                good_rec = json.loads(
                    (runs_root / "openjiuwen" / t_good_sse["id"] / "result.json").read_bytes()
                )
                self.assertEqual(good_rec["status"], "completed")
                self.assertEqual(good_rec["trial"]["score"], 1)
                good_tdir = runs_root / "openjiuwen" / t_good_sse["id"] / good_rec["trace_dir"]
                good_pdoc = json.loads((good_tdir / "provider_requests.json").read_bytes())
                self.assertEqual(good_pdoc["accepted_count"], 1)
                self.assertEqual(good_pdoc["rejected_count"], 0)
                self.assertTrue(good_pdoc["requests"][0]["response_valid"])
                self.assertEqual(len(good_pdoc["requests"][0]["response_sha256"]), 64)

                # Offline forgery: rewriting an accepted entry to status_code=401 or path='/v1/models'
                # or response_valid=False MUST fail closed in pending()!
                orig_res = (runs_root / "openjiuwen" / t_good_sse["id"] / "result.json").read_bytes()
                orig_ev = (good_tdir / "agent_result.json").read_bytes()
                orig_pr = (good_tdir / "provider_requests.json").read_bytes()
                for mut_fn, err_pat in (
                    (lambda r: r.__setitem__("status_code", 401), "HTTP 200 inference response"),
                    (lambda r: r.__setitem__("path", "/v1/models"), "allowed inference endpoint"),
                    (
                        lambda r: r.__setitem__("response_valid", False),
                        "HTTP 200 inference response",
                    ),
                ):
                    fp = json.loads(orig_pr)
                    mut_fn(fp["requests"][0])
                    fp_raw = json.dumps(fp).encode("utf-8")
                    (good_tdir / "provider_requests.json").write_bytes(fp_raw)
                    fe = json.loads(orig_ev)
                    fe["provider_requests_sha256"] = hashlib.sha256(fp_raw).hexdigest()
                    fe_raw = json.dumps(fe).encode("utf-8")
                    (good_tdir / "agent_result.json").write_bytes(fe_raw)
                    fr = json.loads(orig_res)
                    fr["trial"]["trace"] = hashlib.sha256(fe_raw).hexdigest()
                    fr_raw = json.dumps(fr).encode("utf-8")
                    (good_tdir / "result.json").write_bytes(fr_raw)
                    (runs_root / "openjiuwen" / t_good_sse["id"] / "result.json").write_bytes(
                        fr_raw
                    )
                    with self.assertRaisesRegex(ValueError, err_pat):
                        macarena.pending(
                            plan_data,
                            runs_root,
                            "openjiuwen",
                            [t_good_sse["id"]],
                            profile=profile,
                            product_meta=product_meta,
                            require_proxy=True,
                        )
                (good_tdir / "provider_requests.json").write_bytes(orig_pr)
                (good_tdir / "agent_result.json").write_bytes(orig_ev)
                (good_tdir / "result.json").write_bytes(orig_res)
                (runs_root / "openjiuwen" / t_good_sse["id"] / "result.json").write_bytes(orig_res)

                # Verify fail-closed gateway response buffering and gzip bomb protection:
                # 1) Invalid HTTP 200 JSON from upstream MUST return HTTP 502 (never 200 or raw body);
                # 2) Oversized gzip payload (> MAX_PROXY_RESPONSE_BYTES decompressed) MUST return
                #    HTTP 502 without raising ValueError on flush() or leaking an in-flight slot!
                import gzip as _gzip

                bomb_srv_mode = {"kind": "fake_200"}

                class BombOrInvalidUpstream(http.server.BaseHTTPRequestHandler):
                    def log_message(self, fmt, *args):
                        return

                    def do_POST(self):
                        n = int(self.headers.get("Content-Length") or 0)
                        if n:
                            _ = self.rfile.read(n)
                        if bomb_srv_mode["kind"] == "gzip_bomb":
                            comp = _gzip.compress(b"A" * 8192)
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Encoding", "gzip")
                            self.send_header("Content-Length", str(len(comp)))
                            self.end_headers()
                            self.wfile.write(comp)
                        else:
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.end_headers()
                            self.wfile.write(b'{"id":"SENSITIVE_MALFORMED_200_BODY"}')

                bomb_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), BombOrInvalidUpstream)
                bomb_port = int(bomb_srv.server_address[1])
                threading.Thread(target=bomb_srv.serve_forever, daemon=True).start()
                try:
                    with (
                        mock.patch.object(runner, "MAX_PROXY_RESPONSE_BYTES", 2048),
                        mock.patch.object(runner, "_resolve_provider_ip", return_value="127.0.0.1"),
                    ):
                        bgw = runner._TrialGateway(
                            "127.0.0.1",
                            allow_cdp=False,
                            provider_url=f"http://mock-provider.example:{bomb_port}/v1",
                            api_key="k",
                            profile=profile,
                            timeout_s=30,
                        )
                        try:
                            assert bgw.api_port is not None
                            valid_body = json.dumps(
                                {
                                    "model": profile["model"],
                                    "reasoning_effort": profile["reasoning_effort"],
                                    "messages": [],
                                }
                            ).encode("utf-8")
                            for bkind in ("fake_200", "gzip_bomb"):
                                bomb_srv_mode["kind"] = bkind
                                b_req = runner.urllib.request.Request(
                                    f"http://127.0.0.1:{bgw.api_port}/v1/chat/completions",
                                    data=valid_body,
                                    headers={
                                        "Content-Type": "application/json",
                                        "Authorization": f"Bearer {bgw.proxy_auth_token}",
                                    },
                                    method="POST",
                                )
                                with self.assertRaises(runner.urllib.error.HTTPError) as he:
                                    runner._NO_PROXY.open(b_req, timeout=5)
                                self.assertEqual(he.exception.code, 502)
                                err_body = he.exception.read().decode("utf-8", errors="replace")
                                self.assertNotIn("SENSITIVE_MALFORMED_200_BODY", err_body)
                            bev = bgw.export_provider_evidence(
                                product="openjiuwen",
                                task_id=t_good_sse["id"],
                                trial_token="btok",
                                expected_model=profile["model"],
                                expected_reasoning_effort=profile["reasoning_effort"],
                            )
                            self.assertEqual(bev["accepted_count"], 0)
                            self.assertEqual(bev["upstream_error_count"], 2)
                            self.assertEqual(len(bev["requests"]), 2)
                        finally:
                            bgw.close()
                finally:
                    bomb_srv.shutdown()
                    bomb_srv.server_close()
        finally:
            prov_srv.shutdown()
            prov_srv.server_close()

    def test_concurrent_second_runner_cannot_delete_active_clone_or_corrupt_metadata(self):
        import contextlib as ctxlib
        import io
        import threading

        runner = _load_runner()
        items = macarena.inventory()
        t_first, t_second = items[0], items[1]
        rev_a = "41f28a14943074793dea3c267b9be704c22058ad"
        rev_b = "351da92bc9ee8242a98d36f9aca8101055655d46"

        trial_active = threading.Event()
        release_trial = threading.Event()
        hold_first_trial = {"active": True}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            upstream = root / "upstream"
            for target in items:
                tf = upstream / target["path"]
                tf.parent.mkdir(parents=True, exist_ok=True)
                tf.write_text(
                    json.dumps(
                        {
                            "id": target["id"],
                            "instruction": target["prompt"],
                            "before_grading_delay_seconds": 0,
                            "evaluator": [["echo true", 100]],
                        }
                    ),
                    encoding="utf-8",
                )
            (upstream / "vm_files/server").mkdir(parents=True)
            (upstream / "vm_files/server/main.py").write_text("# stub\n", encoding="utf-8")

            work = root / "work"
            _write_valid_utm_template(work)
            (work / "guest_key").write_text("admin-key", encoding="utf-8")
            out_dir = root / "out"
            runs_root = out_dir / "runs"
            bin_dir = root / "bin"
            bin_dir.mkdir()

            # Use a platform /bin/sh adapter so cold macOS CI VMs execute Seatbelt instantly
            # without a 30s Python.framework cold code-signing scan on the first test.
            sh_adapter = bin_dir / "sh_adapter.sh"
            sh_adapter.write_text(
                "#!/bin/sh\n"
                'printf \'{"status":"completed","turns":1,"actions":1,"elapsed_ms":20,'
                '"input_tokens":0,"cache_read_tokens":0,"output_tokens":0}\\n\' > "$2"\n',
                encoding="utf-8",
            )
            sh_adapter.chmod(0o755)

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

            def fake_grader_provision(ip, bootstrap_key, grader_dir, **_kw):
                gk = grader_dir / "grader_root_ed25519"
                gk.write_text("root-key", encoding="utf-8")
                return gk

            fake_utm = _make_fake_utmctl(work)
            destroy_calls: list[str] = []
            orig_destroy = runner._destroy_disposable_clone

            def tracked_destroy(w, **kw):
                destroy_calls.append(str(kw.get("clone_name")))
                return orig_destroy(w, **kw)

            orig_invoke = runner.invoke_adapter

            def paused_invoke_adapter(*a, **kw):
                res = orig_invoke(*a, **kw)
                if hold_first_trial["active"]:
                    hold_first_trial["active"] = False
                    trial_active.set()
                    release_trial.wait(timeout=20.0)
                return res

            def fake_plan(_checkout, products=tuple(macarena.LABELS)):
                return {
                    "release": macarena.EDITION,
                    "revision": macarena.REVISION,
                    "source": macarena.SOURCE,
                    "tasks_verified": True,
                    "products": list(products),
                    "overrides": sorted(macarena.overrides()),
                    "trials": [
                        {
                            "id": it["id"],
                            "category": it["category"],
                            "path": it["path"],
                            "sha256": it["sha256"],
                            "prompt": it["prompt"],
                        }
                        for it in items
                    ],
                }

            probe_errors: list[BaseException] = []
            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("LIVESTAGE_MODEL_BASE_URL", "LIVESTAGE_MODEL_API_KEY", "OPENAI_API_KEY")
            }

            with (
                sandbox_patch,
                mock.patch.dict(os.environ, clean_env, clear=True),
                mock.patch.object(runner.macarena, "plan", side_effect=fake_plan),
                mock.patch.object(runner, "_utm_documents_dir", return_value=root / "utm_docs"),
                mock.patch.object(runner, "utmctl", side_effect=fake_utm),
                mock.patch.object(
                    runner, "_destroy_disposable_clone", side_effect=tracked_destroy
                ),
                mock.patch.object(runner, "invoke_adapter", side_effect=paused_invoke_adapter),
                mock.patch.object(
                    runner, "provision_grader_channel", side_effect=fake_grader_provision
                ),
                mock.patch.object(runner, "guest_http", return_value=b"png"),
                mock.patch.object(runner, "capture_grader_screenshot", return_value=b"png"),
                mock.patch.object(
                    runner,
                    "run_grader_bash",
                    return_value={"status": "success", "output": "true", "returncode": 0},
                ),
                mock.patch.object(runner, "probe_guest_cdp", return_value=""),
                mock.patch.object(runner.subprocess, "run", side_effect=fake_run),
            ):
                attempt_1 = runs_root / "openjiuwen" / t_first["id"] / "attempt.json"
                in_prog_1 = runs_root / "openjiuwen" / t_first["id"] / "clone_in_progress.json"

                def run_concurrent_probes():
                    try:
                        if not trial_active.wait(timeout=20.0):
                            raise AssertionError("Runner 1 never reached active trial barrier")
                        self.assertTrue(attempt_1.is_file())
                        self.assertTrue(in_prog_1.is_file())
                        self.assertEqual(len(runner.parse_utmctl_list(fake_utm("list"))), 2)
                        self.assertEqual(destroy_calls, [])

                        # 1) Separate OS subprocess attempting reconcile_in_progress_clones
                        #    on the same runs_root MUST fail immediately via OS flock!
                        sub_probe = real_run(
                            [
                                sys.executable,
                                "-c",
                                (
                                    "import importlib.util, pathlib; "
                                    f"spec = importlib.util.spec_from_file_location('r', {str(MACARENA_SCRIPTS / 'run.py')!r}); "
                                    "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); "
                                    f"m.reconcile_in_progress_clones(pathlib.Path({str(work)!r}), pathlib.Path({str(runs_root)!r}))"
                                ),
                            ],
                            capture_output=True,
                            text=True,
                            timeout=15,
                        )
                        self.assertNotEqual(sub_probe.returncode, 0)
                        self.assertIn(
                            "already locked by another active runner", sub_probe.stderr
                        )

                        # 2) Concurrent second runner invocation (for another product and task!)
                        #    against the same out_dir MUST fail closed before metadata updates or
                        #    clone reconciliation, leaving Runner 1's active VM untouched!
                        err_buf = io.StringIO()
                        with (
                            ctxlib.redirect_stderr(err_buf),
                            self.assertRaises(SystemExit) as r2_exit,
                        ):
                            runner.main(
                                [
                                    str(upstream),
                                    str(work),
                                    str(out_dir),
                                    "--product",
                                    "deepseek-harness",
                                    "--product-name",
                                    "deepseek-harness",
                                    "--product-revision",
                                    rev_b,
                                    "--adapter-cmd",
                                    str(sh_adapter),
                                    "--ids",
                                    t_second["id"],
                                ]
                            )
                        self.assertNotEqual(r2_exit.exception.code, 0)
                        self.assertIn(
                            "already locked by another active runner", err_buf.getvalue()
                        )
                        self.assertEqual(destroy_calls, [])
                        self.assertEqual(len(runner.parse_utmctl_list(fake_utm("list"))), 2)
                        self.assertEqual(
                            list(json.loads((out_dir / "products.json").read_bytes())),
                            ["openjiuwen"],
                        )
                    except BaseException as exc:  # noqa: BLE001
                        probe_errors.append(exc)
                    finally:
                        release_trial.set()

                probe_thread = threading.Thread(target=run_concurrent_probes)
                probe_thread.start()
                try:
                    runner.main(
                        [
                            str(upstream),
                            str(work),
                            str(out_dir),
                            "--product",
                            "openjiuwen",
                            "--product-name",
                            "openJiuwen",
                            "--product-revision",
                            rev_a,
                            "--adapter-cmd",
                            str(sh_adapter),
                            "--ids",
                            t_first["id"],
                            "--timeout-s",
                            "30",
                        ]
                    )
                finally:
                    release_trial.set()
                    probe_thread.join(timeout=20.0)

                self.assertFalse(probe_thread.is_alive())
                if probe_errors:
                    raise probe_errors[0]
                self.assertEqual(len(destroy_calls), 1)
                self.assertEqual(len(runner.parse_utmctl_list(fake_utm("list"))), 1)
                self.assertFalse(attempt_1.exists())
                self.assertFalse(in_prog_1.exists())
                rec1 = json.loads(
                    (runs_root / "openjiuwen" / t_first["id"] / "result.json").read_bytes()
                )
                self.assertEqual(rec1["status"], "completed")
                self.assertEqual(rec1["trial"]["score"], 1)

                # 3) After Runner 1 finishes and releases the lock, Runner 2 succeeds cleanly.
                runner.main(
                    [
                        str(upstream),
                        str(work),
                        str(out_dir),
                        "--product",
                        "deepseek-harness",
                        "--product-name",
                        "deepseek-harness",
                        "--product-revision",
                        rev_b,
                        "--adapter-cmd",
                        str(sh_adapter),
                        "--ids",
                        t_second["id"],
                        "--timeout-s",
                        "30",
                    ]
                )
                rec2 = json.loads(
                    (
                        runs_root / "deepseek-harness" / t_second["id"] / "result.json"
                    ).read_bytes()
                )
                self.assertEqual(rec2["status"], "completed")
                self.assertEqual(rec2["trial"]["score"], 1)

    def test_transient_gateway_errors_retry_and_grader_errors_or_corrupt_json_fail_closed(self):
        import contextlib as ctxlib
        import http.server
        import threading

        runner = _load_runner()
        items = macarena.inventory()
        t_outage, t_retry_sdk, t_eval_fail = items[:3]
        profile = dict(
            model="deepseek-v4.1-flash-1214",
            reasoning_effort="high",
            max_turns=60,
            timeout_s=30,
        )
        product_meta = dict(
            name="openJiuwen",
            revision="41f28a14943074793dea3c267b9be704c22058ad",
            repository="https://github.com/openJiuwen-ai/computer-use",
        )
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
                    prompt=item["prompt"],
                )
                for item in items
            ],
        )

        # 1) Malformed container/status values in check_trial, pending, export, and check_checkout
        #    MUST raise ValueError cleanly (never TypeError or AttributeError).
        for bad_status in (["completed"], {"s": "completed"}, 123):
            with self.assertRaises(ValueError):
                macarena.check_trial(
                    {
                        "score": 0,
                        "upstream_score": 0,
                        "status": bad_status,
                        "turns": 1,
                        "actions": 1,
                        "elapsed_ms": 100,
                        "input_tokens": 10,
                        "cache_read_tokens": 0,
                        "output_tokens": 5,
                        "trace": "a" * 64,
                    }
                )

        prov_state = {"mode": "always_503", "calls": 0}

        class FlakyProvider(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    _ = self.rfile.read(n)
                prov_state["calls"] += 1
                if prov_state["mode"] == "always_503" or (
                    prov_state["mode"] == "fail_first_429" and prov_state["calls"] == 1
                ):
                    code = 503 if prov_state["mode"] == "always_503" else 429
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"error":{"message":"upstream busy"}}')
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(
                    b'{"id":"cmpl-ok","choices":[{"message":{"role":"assistant","content":"ok"}}]}'
                )

        flaky_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FlakyProvider)
        flaky_port = int(flaky_srv.server_address[1])
        threading.Thread(target=flaky_srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                upstream = root / "upstream"
                for target in items[:3]:
                    tf = upstream / target["path"]
                    tf.parent.mkdir(parents=True, exist_ok=True)
                    tf.write_text(
                        json.dumps(
                            {
                                "id": target["id"],
                                "instruction": target["prompt"],
                                "before_grading_delay_seconds": 0,
                                "evaluator": [["echo true", 100]],
                            }
                        ),
                        encoding="utf-8",
                    )
                (upstream / "vm_files/server").mkdir(parents=True)
                (upstream / "vm_files/server/main.py").write_text("# stub\n", encoding="utf-8")

                # Verify check_checkout rejects non-dict manifest or non-string domain/ids with ValueError.
                manifest_p = upstream / "evaluation_examples/machine_0_test.json"
                manifest_p.parent.mkdir(parents=True, exist_ok=True)
                for bad_manifest in ([], {"macarena/system_apps": "not-a-list"}, {"macarena/system_apps": [123]}):
                    manifest_p.write_text(json.dumps(bad_manifest), encoding="utf-8")
                    with (
                        mock.patch.object(
                            macarena.subprocess,
                            "check_output",
                            side_effect=lambda cmd, **_k: (
                                macarena.REVISION if "rev-parse" in cmd else ""
                            ),
                        ),
                        self.assertRaises(ValueError),
                    ):
                        macarena.check_checkout(upstream)

                work = root / "work"
                _write_valid_utm_template(work)
                (work / "guest_key").write_text("admin-key", encoding="utf-8")
                out_dir = root / "out"
                runs_root = out_dir / "runs"
                bin_dir = root / "bin"
                bin_dir.mkdir()

                # Verify pending() rejects non-dict result.json (e.g. []) or list top-level status
                # with ValueError (never AttributeError or TypeError).
                corrupt_task_dir = runs_root / "openjiuwen" / t_outage["id"]
                corrupt_task_dir.mkdir(parents=True, exist_ok=True)
                (corrupt_task_dir / "result.json").write_text("[]", encoding="utf-8")
                with self.assertRaises(ValueError):
                    macarena.pending(
                        plan_data,
                        runs_root,
                        "openjiuwen",
                        [t_outage["id"]],
                        profile=profile,
                        product_meta=product_meta,
                    )
                (corrupt_task_dir / "result.json").write_text(
                    json.dumps(
                        {
                            "release": macarena.EDITION,
                            "product": "openjiuwen",
                            "id": t_outage["id"],
                            "category": t_outage["category"],
                            "task_sha256": t_outage["sha256"],
                            "status": ["bad"],
                        }
                    ),
                    encoding="utf-8",
                )
                with self.assertRaises(ValueError):
                    macarena.pending(
                        plan_data,
                        runs_root,
                        "openjiuwen",
                        [t_outage["id"]],
                        profile=profile,
                        product_meta=product_meta,
                    )
                (corrupt_task_dir / "result.json").unlink()

                # Adapter sends a real profile-compliant gateway request; on 503 before touching guest,
                # reports status='infra_failed' with turns=0, actions=0; on 429 retries once via SDK.
                sdk_adapter = bin_dir / "sdk_retry_adapter.py"
                sdk_adapter.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, os, pathlib, sys, urllib.error, urllib.request\n"
                    "req = json.loads(pathlib.Path(sys.argv[1]).read_text())\n"
                    "opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
                    "body = json.dumps({'model': req['model'], 'reasoning_effort': req['reasoning_effort'], 'messages': [{'role':'user','content':'go'}]}).encode()\n"
                    "headers = {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + os.environ['OPENAI_API_KEY']}\n"
                    "last_err = None\n"
                    "for attempt in range(2):\n"
                    "    r = urllib.request.Request(os.environ['OPENAI_BASE_URL'] + '/chat/completions', data=body, headers=headers, method='POST')\n"
                    "    try:\n"
                    "        with opener.open(r, timeout=10) as resp:\n"
                    "            _ = resp.read()\n"
                    "            pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
                    "                'status': 'completed', 'turns': 1, 'actions': 1,\n"
                    "                'elapsed_ms': 40, 'input_tokens': 10, 'cache_read_tokens': 0, 'output_tokens': 5\n"
                    "            }))\n"
                    "            sys.exit(0)\n"
                    "    except urllib.error.HTTPError as exc:\n"
                    "        last_err = f'HTTP {exc.code}'\n"
                    "        if exc.code == 503:\n"
                    "            break\n"
                    "pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
                    "    'status': 'infra_failed', 'turns': 0, 'actions': 0, 'error': last_err or 'provider down'\n"
                    "}))\n"
                    "sys.exit(1)\n",
                    encoding="utf-8",
                )
                sdk_adapter.chmod(0o755)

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

                def fake_grader_provision(ip, bootstrap_key, grader_dir, **_kw):
                    gk = grader_dir / "grader_root_ed25519"
                    gk.write_text("root-key", encoding="utf-8")
                    return gk

                grader_mode = {"fail": False}

                def conditional_grader_bash(ip, grader_key, script, timeout=30):
                    if grader_mode["fail"]:
                        return {
                            "status": "error",
                            "output": "",
                            "error": "bash: missing_tool: command not found",
                            "returncode": 127,
                        }
                    return {"status": "success", "output": "true", "returncode": 0}

                by_id = {t["id"]: t for t in plan_data["trials"]}
                with (
                    sandbox_patch,
                    mock.patch.object(runner, "_resolve_provider_ip", return_value="127.0.0.1"),
                    mock.patch.dict(
                        os.environ,
                        {"LIVESTAGE_MODEL_BASE_URL": f"http://mock-provider.example:{flaky_port}/v1"},
                    ),
                    mock.patch.object(runner, "_utm_documents_dir", return_value=root / "utm_docs"),
                    mock.patch.object(runner, "utmctl", side_effect=_make_fake_utmctl(work)),
                    mock.patch.object(
                        runner, "provision_grader_channel", side_effect=fake_grader_provision
                    ),
                    mock.patch.object(runner, "guest_http", return_value=b"png"),
                    mock.patch.object(runner, "capture_grader_screenshot", return_value=b"png"),
                    mock.patch.object(
                        runner, "run_grader_bash", side_effect=conditional_grader_bash
                    ),
                    mock.patch.object(runner, "probe_guest_cdp", return_value=""),
                    mock.patch.object(runner.subprocess, "run", side_effect=fake_run),
                ):
                    # 2a) Real gateway HTTP 503 outage before any guest contact preserves retryable
                    #     InfraBootstrapError -> status='infra_failed' (NOT a permanent profile failure!).
                    prov_state["mode"] = "always_503"
                    prov_state["calls"] = 0
                    with self.assertRaisesRegex(runner.InfraBootstrapError, "HTTP 503"):
                        runner.run_single_trial(
                            upstream=upstream,
                            work=work,
                            runs_root=runs_root,
                            product="openjiuwen",
                            product_meta=product_meta,
                            profile=profile,
                            trial_spec=by_id[t_outage["id"]],
                            ov=None,
                            template_name="LiveStageMacArena",
                            adapter_cmd=str(sdk_adapter),
                        )
                    self.assertEqual(prov_state["calls"], 1)
                    outage_rec = json.loads(
                        (runs_root / "openjiuwen" / t_outage["id"] / "result.json").read_bytes()
                    )
                    self.assertEqual(outage_rec["status"], "infra_failed")
                    self.assertEqual(
                        macarena.pending(
                            plan_data,
                            runs_root,
                            "openjiuwen",
                            [t_outage["id"]],
                            profile=profile,
                            product_meta=product_meta,
                        ),
                        [t_outage["id"]],
                    )

                    # Rerun after upstream recovers -> succeeds cleanly with score=1!
                    prov_state["mode"] = "healthy"
                    runner.run_single_trial(
                        upstream=upstream,
                        work=work,
                        runs_root=runs_root,
                        product="openjiuwen",
                        product_meta=product_meta,
                        profile=profile,
                        trial_spec=by_id[t_outage["id"]],
                        ov=None,
                        template_name="LiveStageMacArena",
                        adapter_cmd=str(sdk_adapter),
                    )
                    recovered_rec = json.loads(
                        (runs_root / "openjiuwen" / t_outage["id"] / "result.json").read_bytes()
                    )
                    self.assertEqual(recovered_rec["status"], "completed")
                    self.assertEqual(recovered_rec["trial"]["score"], 1)

                    # 2b) Transient 429 on first gateway call followed by successful SDK retry
                    #     succeeds cleanly and reconciles offline!
                    prov_state["mode"] = "fail_first_429"
                    prov_state["calls"] = 0
                    runner.run_single_trial(
                        upstream=upstream,
                        work=work,
                        runs_root=runs_root,
                        product="openjiuwen",
                        product_meta=product_meta,
                        profile=profile,
                        trial_spec=by_id[t_retry_sdk["id"]],
                        ov=None,
                        template_name="LiveStageMacArena",
                        adapter_cmd=str(sdk_adapter),
                    )
                    self.assertEqual(prov_state["calls"], 2)
                    retry_rec = json.loads(
                        (runs_root / "openjiuwen" / t_retry_sdk["id"] / "result.json").read_bytes()
                    )
                    self.assertEqual(retry_rec["status"], "completed")
                    self.assertEqual(retry_rec["trial"]["score"], 1)
                    retry_pdoc = json.loads(
                        (
                            runs_root
                            / "openjiuwen"
                            / t_retry_sdk["id"]
                            / retry_rec["trace_dir"]
                            / "provider_requests.json"
                        ).read_bytes()
                    )
                    self.assertEqual(retry_pdoc["accepted_count"], 1)
                    self.assertEqual(retry_pdoc["rejected_count"], 0)
                    self.assertEqual(retry_pdoc["upstream_error_count"], 1)
                    self.assertEqual(
                        macarena.pending(
                            plan_data,
                            runs_root,
                            "openjiuwen",
                            [t_retry_sdk["id"]],
                            profile=profile,
                            product_meta=product_meta,
                            require_proxy=True,
                        ),
                        [],
                    )

                    # 2c) Grader execution failure (nonzero returncode / missing tool) MUST NOT
                    #     be silently converted into score=0; it raises and records post_action_failed!
                    grader_mode["fail"] = True
                    prov_state["mode"] = "healthy"
                    with self.assertRaisesRegex(RuntimeError, "execution error"):
                        runner.run_single_trial(
                            upstream=upstream,
                            work=work,
                            runs_root=runs_root,
                            product="openjiuwen",
                            product_meta=product_meta,
                            profile=profile,
                            trial_spec=by_id[t_eval_fail["id"]],
                            ov=None,
                            template_name="LiveStageMacArena",
                            adapter_cmd=str(sdk_adapter),
                        )
                    eval_fail_rec = json.loads(
                        (runs_root / "openjiuwen" / t_eval_fail["id"] / "result.json").read_bytes()
                    )
                    self.assertEqual(eval_fail_rec["status"], "post_action_failed")
                    self.assertNotIn("trial", eval_fail_rec)
                    with self.assertRaisesRegex(ValueError, "Unfinalized established attempt"):
                        macarena.pending(
                            plan_data,
                            runs_root,
                            "openjiuwen",
                            [t_eval_fail["id"]],
                            profile=profile,
                            product_meta=product_meta,
                        )
                    (runs_root / "openjiuwen" / t_eval_fail["id"] / "attempt.json").unlink()
                    with self.assertRaisesRegex(
                        ValueError, "Post-action capture or grading failed"
                    ):
                        macarena.pending(
                            plan_data,
                            runs_root,
                            "openjiuwen",
                            [t_eval_fail["id"]],
                            profile=profile,
                            product_meta=product_meta,
                        )
        finally:
            flaky_srv.shutdown()
            flaky_srv.server_close()

    def test_grader_score_reconciliation_bounded_guest_http_pf_flush_and_normalized_evidence(self):
        import contextlib as ctxlib
        import http.server
        import threading

        runner = _load_runner()
        items = macarena.inventory()
        t_zero, t_over = items[0], items[1]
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
                    prompt=item["prompt"],
                )
                for item in items
            ],
        )

        # 1) Verify provision_grader_channel flushes existing PF states and verifies
        #    the post-flush marker over a fresh root@ SSH connection.
        captured_ssh: list[tuple[list[str], str]] = []
        real_run = subprocess.run

        def spy_provision_run(cmd, *args, **kwargs):
            if cmd and cmd[0] == "/usr/bin/ssh-keygen":
                key_path = Path(cmd[-1])
                key_path.write_text("priv", encoding="utf-8")
                key_path.with_suffix(".pub").write_text("ssh-ed25519 AAAATEST grader\n", encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd and cmd[0] == "/usr/bin/ssh":
                captured_ssh.append((list(cmd), str(kwargs.get("input") or "")))
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return real_run(cmd, *args, **kwargs)

        with tempfile.TemporaryDirectory() as gtmp:
            groot = Path(gtmp).resolve()
            bkey = groot / "bootstrap_key"
            bkey.write_text("k", encoding="utf-8")
            gdir = groot / "grader"
            gdir.mkdir()
            with (
                mock.patch.object(
                    runner, "discover_host_ip_for_guest", return_value="192.168.64.1"
                ),
                mock.patch.object(runner, "discover_host_blocked_cidrs", return_value=()),
                mock.patch.object(runner.subprocess, "run", side_effect=spy_provision_run),
            ):
                runner.provision_grader_channel("192.168.64.10", bkey, gdir)
        self.assertEqual(len(captured_ssh), 2)
        self.assertIn("/sbin/pfctl -F states", captured_ssh[0][1])
        self.assertIn("/var/root/.livestage-pf-flushed", captured_ssh[0][1])
        self.assertIn("root@192.168.64.10", captured_ssh[1][0])
        self.assertIn("test -f /var/root/.livestage-pf-flushed", captured_ssh[1][0][-1])

        # 2) Verify guest_http enforces hard size caps and rejects truncated responses.
        guest_mode = {"kind": "oversized_cl"}

        class BadGuestServer(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                if guest_mode["kind"] == "oversized_cl":
                    self.send_response(200)
                    self.send_header("Content-Length", "999999999")
                    self.end_headers()
                    self.wfile.write(b"tiny")
                elif guest_mode["kind"] == "oversized_stream":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"X" * 4096)
                elif guest_mode["kind"] == "truncated":
                    self.send_response(200)
                    self.send_header("Content-Length", "500")
                    self.end_headers()
                    self.wfile.write(b"short")
                else:
                    self.send_response(200)
                    self.send_header("Content-Length", "4")
                    self.end_headers()
                    self.wfile.write(b"good")

        bad_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), BadGuestServer)
        bad_port = int(bad_srv.server_address[1])
        threading.Thread(target=bad_srv.serve_forever, daemon=True).start()
        try:
            orig_open = runner._NO_PROXY.open

            def redir_guest(req, timeout=30.0):
                orig_url = req.full_url if hasattr(req, "full_url") else str(req)
                new_url = orig_url.replace(":5000", f":{bad_port}")
                cloned = runner.urllib.request.Request(
                    new_url,
                    data=getattr(req, "data", None),
                    headers=dict(getattr(req, "headers", {})),
                    method=req.get_method() if hasattr(req, "get_method") else "GET",
                )
                return orig_open(cloned, timeout=timeout)

            with mock.patch.object(runner._NO_PROXY, "open", side_effect=redir_guest):
                for bad_kind, pat in (
                    ("oversized_cl", "Content-Length .* exceeds"),
                    ("oversized_stream", "response exceeded"),
                    ("truncated", "truncated before declared Content-Length"),
                ):
                    guest_mode["kind"] = bad_kind
                    with self.assertRaisesRegex(ValueError, pat):
                        runner.guest_http("127.0.0.1", "/run_bash_script", max_bytes=1024)
                guest_mode["kind"] = "ok"
                self.assertEqual(
                    runner.guest_http("127.0.0.1", "/run_bash_script", max_bytes=1024), b"good"
                )
        finally:
            bad_srv.shutdown()
            bad_srv.server_close()

        # 3) Verify offline grader score reconciliation AND normalized agent_result.json fields!
        class SimpleLLM(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    _ = self.rfile.read(n)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(
                    b'{"id":"cmpl-1","choices":[{"message":{"role":"assistant","content":"ok"}}]}'
                )

        llm_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SimpleLLM)
        llm_port = int(llm_srv.server_address[1])
        threading.Thread(target=llm_srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                upstream = root / "upstream"
                for target in (t_zero, t_over):
                    tf = upstream / target["path"]
                    tf.parent.mkdir(parents=True, exist_ok=True)
                    tf.write_text(
                        json.dumps(
                            {
                                "id": target["id"],
                                "instruction": target["prompt"],
                                "before_grading_delay_seconds": 0,
                                "evaluator": [["echo false", 100]],
                            }
                        ),
                        encoding="utf-8",
                    )
                (upstream / "vm_files/server").mkdir(parents=True)
                (upstream / "vm_files/server/main.py").write_text("# stub\n", encoding="utf-8")

                work = root / "work"
                _write_valid_utm_template(work)
                (work / "guest_key").write_text("admin-key", encoding="utf-8")
                out_dir = root / "out"
                runs_root = out_dir / "runs"
                bin_dir = root / "bin"
                bin_dir.mkdir()

                # Valid completed adapter within budget (grader returns 'false' -> score=0).
                ok_adapter = bin_dir / "ok_zero.py"
                ok_adapter.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, os, pathlib, sys, urllib.request\n"
                    "req = json.loads(pathlib.Path(sys.argv[1]).read_text())\n"
                    "opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
                    "body = json.dumps({'model': req['model'], 'reasoning_effort': req['reasoning_effort'], 'messages': []}).encode()\n"
                    "r = urllib.request.Request(os.environ['OPENAI_BASE_URL'] + '/chat/completions', data=body, headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + os.environ['OPENAI_API_KEY']}, method='POST')\n"
                    "assert opener.open(r, timeout=5).status == 200\n"
                    "pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
                    "    'status': 'completed', 'turns': 1, 'actions': 1,\n"
                    "    'elapsed_ms': 1, 'input_tokens': 10, 'cache_read_tokens': 0, 'output_tokens': 5\n"
                    "}))\n",
                    encoding="utf-8",
                )
                ok_adapter.chmod(0o755)

                # Adapter crosses 1000ms budget while writing status='completed' in staged output;
                # persisted agent_result.json MUST normalize status='timeout', timed_out=True, and elapsed_ms!
                over_adapter = bin_dir / "over_budget.py"
                over_adapter.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, os, pathlib, sys, urllib.request\n"
                    "req = json.loads(pathlib.Path(sys.argv[1]).read_text())\n"
                    "opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
                    "body = json.dumps({'model': req['model'], 'reasoning_effort': req['reasoning_effort'], 'messages': []}).encode()\n"
                    "r = urllib.request.Request(os.environ['OPENAI_BASE_URL'] + '/chat/completions', data=body, headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + os.environ['OPENAI_API_KEY']}, method='POST')\n"
                    "assert opener.open(r, timeout=5).status == 200\n"
                    "pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
                    "    'status': 'completed', 'turns': 1, 'actions': 1,\n"
                    "    'elapsed_ms': 1500, 'input_tokens': 10, 'cache_read_tokens': 0, 'output_tokens': 5\n"
                    "}))\n",
                    encoding="utf-8",
                )
                over_adapter.chmod(0o755)

                if not Path("/usr/bin/sandbox-exec").is_file():
                    stub_sb = bin_dir / "stub-sandbox.sh"
                    stub_sb.write_text('#!/bin/sh\nshift 2\nexec "$@"\n', encoding="utf-8")
                    stub_sb.chmod(0o755)
                    sandbox_patch = mock.patch.object(runner, "SANDBOX_EXEC", stub_sb)
                else:
                    sandbox_patch = ctxlib.nullcontext()

                def fake_run(cmd, *args, **kwargs):
                    if cmd and cmd[0] in ("/usr/bin/scp", "/usr/bin/ssh"):
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    return real_run(cmd, *args, **kwargs)

                def fake_grader_provision(ip, bootstrap_key, grader_dir, **_kw):
                    gk = grader_dir / "grader_root_ed25519"
                    gk.write_text("root-key", encoding="utf-8")
                    return gk

                by_id = {t["id"]: t for t in plan_data["trials"]}
                with (
                    sandbox_patch,
                    mock.patch.object(runner, "_resolve_provider_ip", return_value="127.0.0.1"),
                    mock.patch.dict(
                        os.environ,
                        {"LIVESTAGE_MODEL_BASE_URL": f"http://mock-provider.example:{llm_port}/v1"},
                    ),
                    mock.patch.object(runner, "_utm_documents_dir", return_value=root / "utm_docs"),
                    mock.patch.object(runner, "utmctl", side_effect=_make_fake_utmctl(work)),
                    mock.patch.object(
                        runner, "provision_grader_channel", side_effect=fake_grader_provision
                    ),
                    mock.patch.object(runner, "guest_http", return_value=b"png"),
                    mock.patch.object(runner, "capture_grader_screenshot", return_value=b"png"),
                    mock.patch.object(
                        runner,
                        "run_grader_bash",
                        return_value={"status": "success", "output": "false", "returncode": 0},
                    ),
                    mock.patch.object(runner, "probe_guest_cdp", return_value=""),
                    mock.patch.object(runner.subprocess, "run", side_effect=fake_run),
                ):
                    runner.run_single_trial(
                        upstream=upstream,
                        work=work,
                        runs_root=runs_root,
                        product="openjiuwen",
                        product_meta=product_meta,
                        profile={**profile, "timeout_s": 30},
                        trial_spec=by_id[t_zero["id"]],
                        ov=None,
                        template_name="LiveStageMacArena",
                        adapter_cmd=str(ok_adapter),
                    )
                    runner.run_single_trial(
                        upstream=upstream,
                        work=work,
                        runs_root=runs_root,
                        product="openjiuwen",
                        product_meta=product_meta,
                        profile=profile,
                        trial_spec=by_id[t_over["id"]],
                        ov=None,
                        template_name="LiveStageMacArena",
                        adapter_cmd=str(over_adapter),
                    )

                # Check over-budget trial persisted normalized status='timeout' and actual_ms in agent_result.json!
                over_rec = json.loads(
                    (runs_root / "openjiuwen" / t_over["id"] / "result.json").read_bytes()
                )
                over_ev = json.loads(
                    (
                        runs_root
                        / "openjiuwen"
                        / t_over["id"]
                        / over_rec["trace_dir"]
                        / "agent_result.json"
                    ).read_bytes()
                )
                self.assertEqual(over_rec["trial"]["status"], "timeout")
                self.assertEqual(over_ev["status"], "timeout")
                self.assertTrue(over_ev["timed_out"])
                self.assertEqual(over_ev["elapsed_ms"], over_rec["trial"]["elapsed_ms"])

                # Check within-budget completed failed trial (score=0): changing ONLY score and
                # upstream_score to 1 in BOTH result.json copies MUST fail closed in pending() & export()!
                zero_folder = runs_root / "openjiuwen" / t_zero["id"]
                orig_zero_bytes = (zero_folder / "result.json").read_bytes()
                zero_rec = json.loads(orig_zero_bytes)
                zero_ev = json.loads(
                    (zero_folder / zero_rec["trace_dir"] / "agent_result.json").read_bytes()
                )
                # Understated 1ms adapter elapsed_ms was replaced by runner wall_ms in agent_result.json!
                self.assertEqual(zero_ev["elapsed_ms"], zero_rec["trial"]["elapsed_ms"])
                self.assertGreater(zero_ev["elapsed_ms"], 1)
                self.assertEqual(zero_rec["status"], "completed")
                self.assertEqual(zero_rec["trial"]["score"], 0)
                self.assertEqual(
                    macarena.pending(
                        plan_data,
                        runs_root,
                        "openjiuwen",
                        [t_zero["id"]],
                        profile={**profile, "timeout_s": 30},
                        product_meta=product_meta,
                        require_proxy=True,
                    ),
                    [],
                )

                forged_zero = json.loads(orig_zero_bytes)
                forged_zero["trial"]["score"] = 1
                forged_zero["trial"]["upstream_score"] = 1
                forged_zero_raw = json.dumps(forged_zero).encode("utf-8")
                (zero_folder / "result.json").write_bytes(forged_zero_raw)
                (zero_folder / zero_rec["trace_dir"] / "result.json").write_bytes(forged_zero_raw)
                with self.assertRaisesRegex(
                    ValueError, "Trial score differs from verified grader evidence"
                ):
                    macarena.pending(
                        plan_data,
                        runs_root,
                        "openjiuwen",
                        [t_zero["id"]],
                        profile={**profile, "timeout_s": 30},
                        product_meta=product_meta,
                        require_proxy=True,
                    )
        finally:
            llm_srv.shutdown()
            llm_srv.server_close()

    def test_eval_bash_spec_parses_strict_boolean_final_line(self) -> None:
        runner = _load_runner()
        grader_key = Path("/tmp/fake_grader_key")
        cases_zero = [
            "false\n",
            "False\n\n",
            "diagnostic: checking true condition\nFalse\n",
            "shortcut_named_true_backup\nfalse\n",
        ]
        for out in cases_zero:
            with mock.patch.object(
                runner,
                "run_grader_bash",
                return_value={"status": "success", "output": out, "returncode": 0},
            ):
                score, err = runner.eval_bash_spec("192.0.2.10", grader_key, [["cmd", 100]])
                self.assertEqual((score, err), (0, None), msg=f"unexpected result for {out!r}")

        cases_one = [
            "true\n",
            "True\n\n",
            "Archive Projects\nTrue\n",
            "diagnostic: false branch skipped\ntrue\n",
        ]
        for out in cases_one:
            with mock.patch.object(
                runner,
                "run_grader_bash",
                return_value={"status": "success", "output": out, "returncode": 0},
            ):
                score, err = runner.eval_bash_spec("192.0.2.10", grader_key, [["cmd", 100]])
                self.assertEqual((score, err), (1, None), msg=f"unexpected result for {out!r}")

        for malformed in ("not true\n", "trueish\n", "result: true\n", "", "   \n"):
            with mock.patch.object(
                runner,
                "run_grader_bash",
                return_value={"status": "success", "output": malformed, "returncode": 0},
            ):
                score, err = runner.eval_bash_spec("192.0.2.10", grader_key, [["cmd", 100]])
                self.assertIsNone(score, msg=f"expected None for {malformed!r}")
                self.assertIn("non-boolean output", err or "")

    def test_no_proxy_rejects_guest_http_redirects_to_host_targets(self) -> None:
        import http.server
        import threading
        import urllib.error

        runner = _load_runner()
        canary_hits = {"count": 0}

        class CanaryHostServer(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                canary_hits["count"] += 1
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"webSocketDebuggerUrl":"ws://127.0.0.1/devtools/browser/1"}')

            do_POST = do_GET

        canary_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), CanaryHostServer)
        canary_port = int(canary_srv.server_address[1])
        threading.Thread(target=canary_srv.serve_forever, daemon=True).start()

        class RedirectingGuestServer(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _redirect(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    _ = self.rfile.read(length)
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{canary_port}/secret")
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_GET = _redirect
            do_POST = _redirect

        guest_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RedirectingGuestServer)
        guest_port = int(guest_srv.server_address[1])
        threading.Thread(target=guest_srv.serve_forever, daemon=True).start()
        try:
            orig_req = runner.urllib.request.Request

            def rewrite_guest_port(url, *args, **kwargs):
                patched = str(url).replace(":5000/", f":{guest_port}/")
                return orig_req(patched, *args, **kwargs)

            with tempfile.TemporaryDirectory() as tmp:
                fixture = Path(tmp) / "input.txt"
                fixture.write_bytes(b"hello")
                with mock.patch.object(
                    runner.urllib.request, "Request", side_effect=rewrite_guest_port
                ):
                    with self.assertRaises(urllib.error.HTTPError) as ctx_get:
                        runner.guest_http("127.0.0.1", "/screenshot", timeout=3.0)
                    self.assertEqual(ctx_get.exception.code, 302)
                    with self.assertRaises(urllib.error.HTTPError) as ctx_post:
                        runner.guest_http(
                            "127.0.0.1", "/run_bash_script", {"script": "true"}, timeout=3.0
                        )
                    self.assertEqual(ctx_post.exception.code, 302)
                    with self.assertRaises(urllib.error.HTTPError) as ctx_up:
                        runner.upload_guest_file("127.0.0.1", fixture, "/tmp/out.txt", timeout=3.0)
                    self.assertEqual(ctx_up.exception.code, 302)

            orig_open = runner._NO_PROXY.open

            def rewrite_cdp_open(fullurl, *args, **kwargs):
                if isinstance(fullurl, str):
                    fullurl = fullurl.replace(":9222/", f":{guest_port}/")
                return orig_open(fullurl, *args, **kwargs)

            with mock.patch.object(runner._NO_PROXY, "open", side_effect=rewrite_cdp_open):
                self.assertEqual(runner.probe_guest_cdp("127.0.0.1", "Open browser"), "")

            self.assertEqual(canary_hits["count"], 0)
        finally:
            guest_srv.shutdown()
            guest_srv.server_close()
            canary_srv.shutdown()
            canary_srv.server_close()

    def test_communicate_bounded_times_out_when_child_stops_reading_large_stdin(self) -> None:
        import time

        runner = _load_runner()
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        t0 = time.monotonic()
        try:
            with self.assertRaises(subprocess.TimeoutExpired):
                runner._communicate_bounded(
                    proc,
                    input_bytes=b"x" * (2 * 1024 * 1024),
                    max_stdout=4096,
                    max_stderr=4096,
                    timeout=0.3,
                )
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 4.0)
            self.assertIsNotNone(proc.poll())
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)

    def test_egress_ip_literal_rejection_and_bounded_streaming_guest_upload(self) -> None:
        import http.server
        import socket
        import threading

        runner = _load_runner()

        # 1) Raw IPv4, IPv6, bracketed IPv6, and numeric IP literals MUST raise ValueError
        #    before getaddrinfo is called (even if getaddrinfo would return a global IPv4).
        with mock.patch.object(
            runner.socket,
            "getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
        ) as mocked_gai:
            for literal in (
                "93.184.216.34",
                "127.0.0.1",
                "192.168.64.1",
                "::1",
                "[::1]",
                "2001:4860:4860::8888",
                "2130706433",
                "0x5db8d822",
                "127.1",
            ):
                with self.assertRaisesRegex(ValueError, "IP literals are forbidden"):
                    runner._resolve_public_egress_ip(literal, ())
                with self.assertRaisesRegex(ValueError, "IP literals are forbidden"):
                    runner._GuestEgressProxy(
                        bind_ip="127.0.0.1",
                        expected_guest_ip="127.0.0.1",
                        allowed_hosts=(literal,),
                    )
            self.assertEqual(mocked_gai.call_count, 0)
            self.assertEqual(runner._resolve_public_egress_ip("example.com", ()), "93.184.216.34")
            self.assertEqual(mocked_gai.call_count, 1)

        # 2) upload_guest_file streams valid multipart uploads and rejects oversized/symlinked
        #    fixtures before sending any network request.
        received: list[tuple[str, int, bytes]] = []

        class UploadCaptureHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                cl = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(cl)
                received.append((self.headers.get("Content-Type") or "", cl, body))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                resp = b'{"status":"success"}'
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        up_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), UploadCaptureHandler)
        up_port = int(up_srv.server_address[1])
        threading.Thread(target=up_srv.serve_forever, daemon=True).start()
        try:
            orig_req = runner.urllib.request.Request

            def rewrite_port(url, *args, **kwargs):
                return orig_req(str(url).replace(":5000/", f":{up_port}/"), *args, **kwargs)

            with (
                tempfile.TemporaryDirectory() as tmp,
                mock.patch.object(runner.urllib.request, "Request", side_effect=rewrite_port),
            ):
                tdir = Path(tmp)
                good_file = tdir / "report.pdf"
                payload = b"%PDF-1.4\n" + (b"ABCD" * 5000)
                good_file.write_bytes(payload)
                runner.upload_guest_file(
                    "127.0.0.1", good_file, "/Users/admin/Documents/report.pdf", max_bytes=65536
                )
                self.assertEqual(len(received), 1)
                ctype, cl, body = received[0]
                self.assertIn("multipart/form-data; boundary=", ctype)
                self.assertEqual(cl, len(body))
                self.assertIn(b"/Users/admin/Documents/report.pdf", body)
                self.assertIn(payload, body)

                big_file = tdir / "oversized.bin"
                big_file.write_bytes(b"X" * 2048)
                with self.assertRaisesRegex(ValueError, "exceeds 1024 bytes"):
                    runner.upload_guest_file(
                        "127.0.0.1", big_file, "/Users/admin/oversized.bin", max_bytes=1024
                    )
                sym_file = tdir / "symlink.bin"
                sym_file.symlink_to(good_file)
                with self.assertRaises(ValueError):
                    runner.upload_guest_file(
                        "127.0.0.1", sym_file, "/Users/admin/symlink.bin", max_bytes=65536
                    )
                # Neither rejected upload sent any HTTP request!
                self.assertEqual(len(received), 1)
        finally:
            up_srv.shutdown()
            up_srv.server_close()

    def test_grader_overflow_quiescence_verification_and_directory_fsync(self) -> None:
        runner = _load_runner()

        # 1) _atomic_write_bytes fsyncs newly created parent hierarchy and containing directory.
        fsynced_fds: list[int] = []
        fsynced_dirs: list[Path] = []
        real_open = runner.os.open
        real_fsync = runner.os.fsync
        dir_fd_map: dict[int, Path] = {}

        def spy_open(path_s, flags, *args, **kwargs):
            fd = real_open(path_s, flags, *args, **kwargs)
            p = Path(path_s)
            if p.is_dir():
                dir_fd_map[fd] = p.resolve()
            return fd

        def spy_fsync(fd: int) -> None:
            fsynced_fds.append(fd)
            if fd in dir_fd_map:
                fsynced_dirs.append(dir_fd_map[fd])
            real_fsync(fd)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            nested_marker = root / "runs/prod/task-1/attempt.json"
            with (
                mock.patch.object(runner.os, "open", side_effect=spy_open),
                mock.patch.object(runner.os, "fsync", side_effect=spy_fsync),
            ):
                runner._atomic_write_bytes(nested_marker, b'{"ok":true}\n')
            self.assertEqual(nested_marker.read_bytes(), b'{"ok":true}\n')
            self.assertIn(nested_marker.parent.resolve(), fsynced_dirs)
            self.assertIn((root / "runs/prod").resolve(), fsynced_dirs)
            self.assertIn((root / "runs").resolve(), fsynced_dirs)
            self.assertIn(root, fsynced_dirs)

            # 2) Oversized grader stdout (containing "true\n" within the cap followed by "false\n"
            #    after MAX_GRADER_OUTPUT_BYTES) MUST fail closed on BOTH guest supervisor and host!
            grader_key = root / "grader_root_ed25519"
            grader_key.write_text("root-key", encoding="utf-8")

            real_popen = subprocess.Popen

            def fake_host_overflow_popen(cmd, *args, **kwargs):
                return real_popen(
                    [
                        sys.executable,
                        "-c",
                        "import sys; sys.stdin.read(); sys.stdout.write('true\\n' + 'x'*500 + '\\nfalse\\n')",
                    ],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )

            with (
                mock.patch.object(runner, "MAX_GRADER_OUTPUT_BYTES", 64),
                mock.patch.object(runner.subprocess, "Popen", side_effect=fake_host_overflow_popen),
            ):
                resp_host = runner.run_grader_bash("192.0.2.10", grader_key, "echo test")
                self.assertEqual(resp_host["status"], "error")
                self.assertIn("exceeded size limit", resp_host["error"])
                score, err = runner.eval_bash_spec("192.0.2.10", grader_key, [["echo test", 100]])
                self.assertIsNone(score)
                self.assertIn("exceeded size limit", err or "")

            sup_res = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    runner._GRADER_SUPERVISOR_PY,
                    "5.0",
                    "64",
                    "tok123",
                    sys.executable,
                    "-c",
                    "import sys; sys.stdout.write('true\\n' + 'x'*500 + '\\nfalse\\n')",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(sup_res.returncode, 126)

            # 3) _GUEST_QUIESCE_PY MUST exit nonzero if a kill target survives or a freeze target
            #    remains runnable instead of transitioning to stopped state `T`!
            shim_py = "/usr/bin/python3" if Path("/usr/bin/python3").is_file() else sys.executable
            my_uid = os.getuid()
            base_pids = root / "base_pids"
            base_pids.write_text("1\n424242\n", encoding="utf-8")
            base_ld = root / "base_ld.json"
            base_ld.write_text("{}", encoding="utf-8")
            exe_ov = root / "exe_ov.json"
            exe_ov.write_text(
                json.dumps(
                    {
                        "424242": "/Applications/Visual Studio Code.app/Contents/MacOS/Electron",
                        "434343": "/opt/homebrew/bin/python3",
                    }
                ),
                encoding="utf-8",
            )
            plist_ov = root / "plist_ov.json"
            plist_ov.write_text("{}", encoding="utf-8")
            ld_shim = root / "ld_shim.py"
            ld_shim.write_text(f"#!{shim_py}\nimport sys; sys.exit(0)\n", encoding="utf-8")
            ld_shim.chmod(0o755)

            for bad_case, ps_row in (
                (
                    "runnable_freeze_target",
                    f"  {my_uid}  424242  1  S",
                ),
                (
                    "surviving_kill_target",
                    f"  {my_uid}  434343  1  S",
                ),
            ):
                stub_ps = root / f"ps_{bad_case}.py"
                stub_ps.write_text(
                    f"#!{shim_py}\n"
                    "import sys\n"
                    "m = ' '.join(sys.argv[1:])\n"
                    "if 'uid=,pid=,ppid=,state=' in m:\n"
                    f"    print({ps_row!r})\n"
                    "elif 'pid=,args=' in m:\n"
                    "    print('  424242 /Applications/Visual Studio Code.app/Contents/MacOS/Electron --reuse-window')\n"
                    "    print('  434343 /opt/homebrew/bin/python3 worker.py')\n",
                    encoding="utf-8",
                )
                stub_ps.chmod(0o755)
                q_code = (
                    runner._GUEST_QUIESCE_PY.replace('"/bin/ps"', repr(str(stub_ps)))
                    .replace('"/bin/launchctl"', repr(str(ld_shim)))
                    .replace("os.kill(", "(lambda *_a: (_ for _ in ()).throw(PermissionError('denied')))(")
                    .replace("time.sleep(0.05)", "time.sleep(0.002)")
                    .replace("time.sleep(0.1)", "time.sleep(0.002)")
                )
                q_run = subprocess.run(
                    [
                        shim_py,
                        "-I",
                        "-",
                        str(my_uid),
                        str(base_pids),
                        str(base_ld),
                        str(exe_ov),
                        str(plist_ov),
                        str(my_uid),
                    ],
                    input=q_code,
                    text=True,
                    capture_output=True,
                )
                self.assertNotEqual(q_run.returncode, 0, bad_case)
                self.assertIn(
                    "Guest process quiescence verification failed", q_run.stderr, bad_case
                )

    def test_fragmented_tls_client_hello_and_strict_utm_section_validation(self) -> None:
        import shutil
        import socket
        import threading

        runner = _load_runner()

        # 1) Build a real-structure TLS ClientHello handshake payload and fragment it across
        #    4 separate TLS 0x16 records (splitting both the 4-byte handshake header and SNI).
        def build_client_hello_handshake(hostname: str) -> bytes:
            host_b = hostname.encode("ascii")
            sni_entry = b"\x00" + len(host_b).to_bytes(2, "big") + host_b
            sni_list = len(sni_entry).to_bytes(2, "big") + sni_entry
            sni_ext = b"\x00\x00" + len(sni_list).to_bytes(2, "big") + sni_list
            alpn_ext = b"\x00\x10\x00\x05\x00\x03\x02h2"
            exts = sni_ext + alpn_ext
            body = (
                b"\x03\x03"
                + (b"\x11" * 32)
                + b"\x00"
                + b"\x00\x02\x13\x01"
                + b"\x01\x00"
                + len(exts).to_bytes(2, "big")
                + exts
            )
            return b"\x01" + len(body).to_bytes(3, "big") + body

        def split_tls_records(hs_msg: bytes, cuts: tuple[int, ...]) -> bytes:
            out = bytearray()
            prev = 0
            for cut in (*cuts, len(hs_msg)):
                part = hs_msg[prev:cut]
                out.extend(b"\x16\x03\x01" + len(part).to_bytes(2, "big") + part)
                prev = cut
            return bytes(out)

        good_hs = build_client_hello_handshake("example.com")
        frag_good = split_tls_records(good_hs, (2, 25, len(good_hs) - 11))
        self.assertEqual(runner._extract_tls_sni(frag_good), "example.com")

        bad_hs = build_client_hello_handshake("api.openai.com")
        frag_bad = split_tls_records(bad_hs, (2, 25, len(bad_hs) - 12))
        self.assertEqual(runner._extract_tls_sni(frag_bad), "api.openai.com")

        received_up: list[bytes] = []
        up_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        up_srv.bind(("127.0.0.1", 0))
        up_srv.listen(4)
        up_port = int(up_srv.getsockname()[1])

        def accept_up():
            while True:
                try:
                    conn, _ = up_srv.accept()
                except OSError:
                    break
                buf = bytearray()
                conn.settimeout(1.0)
                with conn:
                    while len(buf) < len(frag_good):
                        try:
                            chunk = conn.recv(4096)
                        except OSError:
                            break
                        if not chunk:
                            break
                        buf.extend(chunk)
                    received_up.append(bytes(buf))
                    with mock.patch.dict(os.environ, {}):
                        try:
                            conn.sendall(b"TLS-UPSTREAM-OK")
                        except OSError:
                            pass

        threading.Thread(target=accept_up, daemon=True).start()
        eg_proxy = runner._GuestEgressProxy(
            bind_ip="127.0.0.1",
            expected_guest_ip="127.0.0.1",
            allowed_hosts=("example.com",),
        )
        try:
            def fake_dial(hostname: str, port: int) -> socket.socket:
                s = socket.create_connection(("127.0.0.1", up_port), timeout=3.0)
                return eg_proxy._track(s)

            with mock.patch.object(eg_proxy, "_dial_allowed_upstream", side_effect=fake_dial):
                # Fragmented domain-fronted ClientHello (api.openai.com across 4 records) -> dropped!
                with socket.create_connection(("127.0.0.1", eg_proxy.port), timeout=3) as s:
                    s.sendall(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n")
                    self.assertIn("200", s.recv(512).decode("latin-1", errors="replace"))
                    s.sendall(frag_bad)
                    s.settimeout(1.5)
                    self.assertEqual(s.recv(64), b"")
                self.assertEqual(len(received_up), 0)

                # Fragmented allowlisted ClientHello (example.com across 4 records) -> forwarded intact!
                with socket.create_connection(("127.0.0.1", eg_proxy.port), timeout=3) as s:
                    s.sendall(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n")
                    self.assertIn("200", s.recv(512).decode("latin-1", errors="replace"))
                    s.sendall(frag_good)
                    s.settimeout(3.0)
                    echo = s.recv(64)
                    self.assertEqual(echo, b"TLS-UPSTREAM-OK")
                self.assertEqual(received_up, [frag_good])
        finally:
            eg_proxy.close()
            up_srv.close()

        # 2) Strict UTM schema validation rejects unknown top-level sections, legacy singular
        #    SharedDirectory attachments, USB sharing, host PTY serials, and System paths.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            base_bundle = _write_valid_utm_template(root / "work", "LiveStageMacArena")
            bad_mutations = [
                (
                    "unknown_top_section",
                    lambda c: c.__setitem__(
                        "CustomAttachments", [{"HostPath": "/Users/host/secret"}]
                    ),
                    "Unvalidated UTM config sections",
                ),
                (
                    "legacy_singular_shared_directory",
                    lambda c: c.__setitem__(
                        "SharedDirectory", [{"DirectoryURL": "file:///Users/host"}]
                    ),
                    "SharedDirectory",
                ),
                (
                    "usb_sharing_enabled",
                    lambda c: c.__setitem__("Input", {"UsbSharing": True}),
                    "USB sharing",
                ),
                (
                    "ptty_serial",
                    lambda c: c.__setitem__("Serial", [{"Mode": "Ptty"}]),
                    "disallowed Mode",
                ),
                (
                    "system_kernel_path",
                    lambda c: c["System"].__setitem__("KernelPath", "/Users/host/vmlinuz"),
                    "external host path",
                ),
            ]
            for name, mut, pat in bad_mutations:
                bdir = root / f"bad_{name}.utm"
                shutil.copytree(base_bundle, bdir)
                cfg = plistlib.loads((bdir / "config.plist").read_bytes())
                cfg["Information"]["Name"] = f"bad_{name}"
                mut(cfg)
                (bdir / "config.plist").write_bytes(plistlib.dumps(cfg))
                with self.assertRaisesRegex(ValueError, pat):
                    runner.validate_utm_template(bdir)

    def test_provider_public_ip_and_rebind_check_egress_connect_slots_and_metadata_symlinks(
        self,
    ) -> None:
        import http.server
        import socket
        import threading
        import urllib.error

        runner = _load_runner()
        prof = {
            "model": "deepseek-v4.1-flash-1214",
            "reasoning_effort": "high",
            "max_turns": 60,
            "timeout_s": 60,
        }

        # 1) Symlinked products.json and profile.json MUST fail closed with ValueError.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            out_dir = root / "out"
            out_dir.mkdir()
            ext_prods = root / "attacker_products.json"
            ext_prods.write_text(
                json.dumps(
                    {
                        "openjiuwen": {
                            "name": "Hijacked",
                            "revision": "41f28a14943074793dea3c267b9be704c22058ad",
                        }
                    }
                ),
                encoding="utf-8",
            )
            (out_dir / "products.json").symlink_to(ext_prods)
            with self.assertRaisesRegex(ValueError, "symlinked products.json"):
                runner.resolve_product(out_dir, "openjiuwen", None, None, None)

            ext_prof = root / "attacker_profile.json"
            ext_prof.write_text(json.dumps(prof), encoding="utf-8")
            (out_dir / "profile.json").symlink_to(ext_prof)
            with self.assertRaisesRegex(ValueError, "symlinked profile.json"):
                runner.resolve_profile(
                    out_dir, model=None, reasoning_effort=None, max_turns=None, timeout_s=None
                )

        # 2) _TrialGateway rejects loopback, private, link-local, userinfo, and DNS-rebinding
        #    provider URLs before any credentials are forwarded to an internal target.
        canary_auth: list[str] = []

        class InternalCanary(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                canary_auth.append(self.headers.get("Authorization") or "")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

        canary_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), InternalCanary)
        canary_port = int(canary_srv.server_address[1])
        threading.Thread(target=canary_srv.serve_forever, daemon=True).start()
        try:
            for bad_url in (
                f"http://127.0.0.1:{canary_port}/v1",
                f"http://169.254.169.254:{canary_port}/v1",
                f"http://192.168.64.1:{canary_port}/v1",
                "https://user:pass@api.example.com/v1",
                "https://api.example.com/v1?leak=1",
            ):
                with self.assertRaises(ValueError):
                    runner._TrialGateway(
                        "127.0.0.1",
                        allow_cdp=False,
                        provider_url=bad_url,
                        api_key="SENSITIVE-MODEL-KEY",
                        profile=prof,
                    )

            # Simulate DNS rebinding: resolves to public IP 93.184.216.34 at gateway init,
            # then rebinds to 127.0.0.1 at connection time when forwarding a valid request!
            rebind_ips = iter(["93.184.216.34", "127.0.0.1"])
            real_gai = socket.getaddrinfo

            def fake_gai(host, port, *args, **kwargs):
                if host == "rebind.provider.example":
                    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (next(rebind_ips), 0))]
                return real_gai(host, port, *args, **kwargs)

            with mock.patch.object(runner.socket, "getaddrinfo", side_effect=fake_gai):
                rebind_gw = runner._TrialGateway(
                    "127.0.0.1",
                    allow_cdp=False,
                    provider_url=f"http://rebind.provider.example:{canary_port}/v1",
                    api_key="SENSITIVE-MODEL-KEY",
                    profile=prof,
                )
                try:
                    assert rebind_gw.api_port is not None
                    req_b = json.dumps(
                        {
                            "model": prof["model"],
                            "reasoning_effort": prof["reasoning_effort"],
                            "messages": [],
                        }
                    ).encode("utf-8")
                    req = runner.urllib.request.Request(
                        f"http://127.0.0.1:{rebind_gw.api_port}/v1/chat/completions",
                        data=req_b,
                        headers={
                            "Content-Type": "application/json",
                            "Authorization": f"Bearer {rebind_gw.proxy_auth_token}",
                        },
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as he:
                        runner._NO_PROXY.open(req, timeout=5)
                    self.assertEqual(he.exception.code, 502)
                finally:
                    rebind_gw.close()
            self.assertEqual(canary_auth, [])
        finally:
            canary_srv.shutdown()
            canary_srv.server_close()

        # 3) 20 concurrent stalled pre-SNI CONNECT connections MUST NOT exhaust the 16 active
        #    upstream egress slots for legitimate guest requests!
        class OkHTTP(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"allowlisted-ok")

        ok_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), OkHTTP)
        ok_port = int(ok_srv.server_address[1])
        threading.Thread(target=ok_srv.serve_forever, daemon=True).start()
        eg_proxy = runner._GuestEgressProxy(
            bind_ip="127.0.0.1",
            expected_guest_ip="127.0.0.1",
            allowed_hosts=("example.com",),
        )
        stalled_socks: list[socket.socket] = []
        try:
            def fake_dial(hostname: str, port: int) -> socket.socket:
                s = socket.create_connection(("127.0.0.1", ok_port), timeout=3.0)
                return eg_proxy._track(s)

            with mock.patch.object(eg_proxy, "_dial_allowed_upstream", side_effect=fake_dial):
                for _ in range(20):
                    st = socket.create_connection(("127.0.0.1", eg_proxy.port), timeout=2.0)
                    stalled_socks.append(st)
                    st.sendall(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n")
                    self.assertIn("200", st.recv(256).decode("latin-1", errors="replace"))
                    # Hold socket open without sending TLS ClientHello!

                # Legitimate allowlisted HTTP GET succeeds immediately despite 20 stalled CONNECTs!
                with socket.create_connection(("127.0.0.1", eg_proxy.port), timeout=2.0) as good:
                    good.sendall(
                        b"GET http://example.com/pkg HTTP/1.1\r\nHost: example.com\r\n\r\n"
                    )
                    good.settimeout(2.0)
                    chunks = []
                    while True:
                        part = good.recv(1024)
                        if not part:
                            break
                        chunks.append(part)
                    resp_text = b"".join(chunks).decode("latin-1", errors="replace")
                    self.assertIn("200", resp_text)
                    self.assertIn("allowlisted-ok", resp_text)
        finally:
            for st in stalled_socks:
                st.close()
            eg_proxy.close()
            ok_srv.shutdown()
            ok_srv.server_close()

    def test_egress_non_loopback_peer_quiesce_system_helper_and_uuid_clone_cleanup(self) -> None:
        import contextlib
        import shutil
        import socket

        runner = _load_runner()

        # 1) _GuestEgressProxy rejects local 127.0.0.1 connections when expected_guest_ip is
        #    the guest VM IP (e.g. 192.0.2.10), preventing host-process proxy attribution.
        eg_proxy = runner._GuestEgressProxy(
            bind_ip="127.0.0.1",
            expected_guest_ip="192.0.2.10",
            allowed_hosts=("example.com",),
        )
        try:
            with socket.create_connection(("127.0.0.1", eg_proxy.port), timeout=2.0) as s:
                s.settimeout(1.5)
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    s.sendall(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")
                reply = b""
                with contextlib.suppress(ConnectionResetError):
                    reply = s.recv(256)
                self.assertEqual(reply, b"")
        finally:
            eg_proxy.close()

        # 2) quiesce_action_for_guest_process kills non-baseline /usr/libexec, /usr/sbin,
        #    /System/Library/Frameworks, and .xpc helpers even when orphaned to ppid=1, while
        #    keeping baseline PIDs and provenance-verified launchd PIDs (ppid=1).
        base = {100, 102}
        verified_ld = {305}
        for trial_pid, sys_exe, sys_args in (
            (810, "/usr/libexec/PlistBuddy", "/usr/libexec/PlistBuddy -c 'Set :Foo Bar' a.plist"),
            (811, "/usr/sbin/screencapture", "/usr/sbin/screencapture /tmp/x.png"),
            (
                812,
                "/System/Library/PrivateFrameworks/Foo.framework/Resources/helper",
                "helper --mutate",
            ),
            (
                813,
                "/System/Library/Frameworks/Foo.framework/XPCServices/Bar.xpc/Contents/MacOS/Bar",
                "Bar",
            ),
        ):
            self.assertEqual(
                runner.quiesce_action_for_guest_process(
                    trial_pid,
                    sys_exe,
                    sys_args,
                    baseline_pids=base,
                    verified_launchd_pids=verified_ld,
                    ppid=1,
                ),
                "kill",
            )
        # Baseline PID 102 and provenance-verified launchd PID 305 (with ppid=1) are kept.
        self.assertEqual(
            runner.quiesce_action_for_guest_process(
                102,
                "/usr/libexec/cfprefsd",
                "/usr/libexec/cfprefsd agent",
                baseline_pids=base,
                verified_launchd_pids=verified_ld,
                ppid=1,
            ),
            "keep",
        )
        self.assertEqual(
            runner.quiesce_action_for_guest_process(
                305,
                "/System/Library/PrivateFrameworks/CalendarPersistence.framework/Resources/CalendarAgent",
                "CalendarAgent",
                baseline_pids=base,
                verified_launchd_pids=verified_ld,
                ppid=1,
            ),
            "keep",
        )
        # Non-launchd child (ppid != 1) is killed even if PID collided with verified_ld.
        self.assertEqual(
            runner.quiesce_action_for_guest_process(
                305,
                "/usr/libexec/cfprefsd",
                "/usr/libexec/cfprefsd agent",
                baseline_pids=set(),
                verified_launchd_pids=verified_ld,
                ppid=999,
            ),
            "kill",
        )

        # 3) _destroy_disposable_clone refuses to delete an unverified same-name bundle or
        #    a pre-existing/mismatched-UUID VM when clone_uuid is empty or differs.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            work = root / "work"
            utm_docs = root / "utm_docs"
            utm_docs.mkdir(parents=True)
            _write_valid_utm_template(
                work, "LiveStageMacArena", vm_uuid="00000000-0000-0000-0000-000000000001"
            )
            unrelated_uuid = "00000000-0000-0000-0000-000000000099"
            unrelated_bundle = _write_valid_utm_template(
                root / "other_host", "livestage-same-name", vm_uuid=unrelated_uuid
            )
            doc_bundle = utm_docs / "livestage-same-name.utm"
            import shutil

            shutil.copytree(unrelated_bundle, doc_bundle)

            deleted_uuids: list[str] = []

            def fake_utm(*args: str) -> str:
                if args[0] == "list":
                    return (
                        "UUID                                 Status   Name\n"
                        "00000000-0000-0000-0000-000000000001 stopped  LiveStageMacArena\n"
                        f"{unrelated_uuid} running  livestage-same-name\n"
                    )
                if args[0] == "delete":
                    deleted_uuids.append(args[1])
                return ""

            with mock.patch.object(runner, "utmctl", side_effect=fake_utm):
                # 3a) Different known clone_uuid MUST NOT stop/delete same-name unrelated VM or bundle!
                with self.assertRaisesRegex(runner.CloneCleanupError, "UUID"):
                    runner._destroy_disposable_clone(
                        work,
                        clone_uuid="00000000-0000-0000-0000-000000000055",
                        clone_name="livestage-same-name",
                        clone_bundle=None,
                        extra_bundle_dirs=(utm_docs,),
                        pre_clone_uuids=("00000000-0000-0000-0000-000000000001",),
                        template_uuid="00000000-0000-0000-0000-000000000001",
                        retries=1,
                        retry_delay_s=0.0,
                    )
                # 3b) Empty clone_uuid with pre-existing UUID in pre_clone_uuids MUST refuse cleanup!
                with self.assertRaisesRegex(runner.CloneCleanupError, "pre-existing VM"):
                    runner._destroy_disposable_clone(
                        work,
                        clone_uuid="",
                        clone_name="livestage-same-name",
                        clone_bundle=None,
                        extra_bundle_dirs=(utm_docs,),
                        pre_clone_uuids=(
                            "00000000-0000-0000-0000-000000000001",
                            unrelated_uuid,
                        ),
                        template_uuid="00000000-0000-0000-0000-000000000001",
                        retries=1,
                        retry_delay_s=0.0,
                    )
                self.assertEqual(deleted_uuids, [])
                self.assertTrue((doc_bundle / "config.plist").is_file())

    def test_seatbelt_blocks_keychain_and_seal_rewrites_plural_networks(self) -> None:
        import shutil

        runner = _load_runner()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            sbox = root / "sbox"
            allowed = root / "allowed"
            prot = root / "prot"
            for d in (sbox, allowed, prot):
                d.mkdir()
            pol = runner.build_seatbelt_policy(
                sandbox_dir=sbox,
                allowed_roots=(allowed,),
                protected_roots=(prot,),
                real_home=Path.home(),
            )
            self.assertNotIn("com.apple.SecurityServer", pol)
            self.assertNotIn("(allow process-exec)\n", pol)
            self.assertIn('(literal "/usr/bin/security")', pol)
            if Path("/usr/bin/sandbox-exec").is_file() and Path("/usr/bin/security").is_file():
                sec_res = subprocess.run(
                    ["/usr/bin/sandbox-exec", "-p", pol, "/usr/bin/security", "list-keychains"],
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(sec_res.returncode, 0)

            src = _write_valid_utm_template(root / "src_w", "SourcePlural")
            src_cfg = plistlib.loads((src / "config.plist").read_bytes())
            orig_mac_0 = "02:aa:bb:cc:dd:01"
            orig_mac_1 = "02:aa:bb:cc:dd:02"
            src_cfg.pop("Network", None)
            src_cfg["Networks"] = [
                {"MacAddress": orig_mac_0, "NetworkMode": "Emulated"},
                {"MacAddress": orig_mac_1, "Mode": "Emulated"},
            ]
            (src / "config.plist").write_bytes(plistlib.dumps(src_cfg))
            dst = root / "dst_w/templates/LiveStageMacArena.utm"
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src, dst)
            runner.sanitize_and_seal_utm_template(src, dst, name="LiveStageMacArena")
            sealed_cfg = plistlib.loads((dst / "config.plist").read_bytes())
            self.assertEqual(len(sealed_cfg["Networks"]), 2)
            self.assertNotEqual(sealed_cfg["Networks"][0]["MacAddress"], orig_mac_0)
            self.assertNotEqual(sealed_cfg["Networks"][1]["MacAddress"], orig_mac_1)
            self.assertEqual(sealed_cfg["Networks"][0]["NetworkMode"], "Shared")
            self.assertEqual(sealed_cfg["Networks"][1]["Mode"], "Shared")
