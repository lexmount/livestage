import json
import tempfile
import unittest
from collections import Counter
from copy import deepcopy
from pathlib import Path

from livestage import macarena
from livestage.paired import build
from livestage.reproduce import totals
from livestage.studies import Study


def sample_study():
    items = macarena.inventory()
    products = {
        "lexmount-cua": {
            "name": "Lexmount CUA",
            "revision": "9740f6499b207d90e48d5f1729e131621d08dc56",
        },
        "openjiuwen": {
            "name": "openJiuwen",
            "revision": "41f28a14943074793dea3c267b9be704c22058ad",
            "repository": "https://github.com/openJiuwen-ai/computer-use",
        },
    }
    rows = []
    for idx, item in enumerate(items):
        rows.append(
            dict(
                id=item["id"],
                category=item["category"],
                task_sha256=item["sha256"],
                prompt=item["prompt"],
                runs={
                    "lexmount-cua": dict(
                        score=1 if idx < 46 else 0,
                        upstream_score=None if idx == 0 else (1 if idx < 44 else 0),
                        status="completed",
                        turns=28,
                        actions=45,
                        elapsed_ms=180000 + idx * 100,
                        input_tokens=400000,
                        cache_read_tokens=360000,
                        output_tokens=4000,
                        trace=f"{idx + 1:064x}",
                    ),
                    "openjiuwen": dict(
                        score=1 if idx < 42 else 0,
                        upstream_score=1 if idx < 40 else 0,
                        status="completed" if idx < 42 else "max_turns",
                        turns=24 if idx < 42 else 60,
                        actions=38,
                        elapsed_ms=150000 + idx * 100,
                        input_tokens=500000,
                        cache_read_tokens=420000,
                        output_tokens=5000,
                        trace=f"{idx + 1001:064x}",
                    ),
                },
            )
        )
    return dict(
        edition="macarena-1",
        source=macarena.SOURCE,
        revision=macarena.REVISION,
        model="deepseek-v4.1-flash-1214",
        reasoning_effort="high",
        max_turns=60,
        timeout_s=1800,
        products=products,
        rows=rows,
    )


class MacArenaStudyTests(unittest.TestCase):
    def test_snapshot_totals_and_bilingual_report_render_all_49_cases(self):
        data = sample_study()
        raw = json.dumps(data).encode("utf-8")
        study = Study(raw)
        snap = study.snapshot()
        self.assertEqual(snap["benchmark"], "macarena")
        self.assertEqual(len(snap["samples"]), 49)
        self.assertEqual(
            Counter(s["group"] for s in snap["samples"]),
            dict(
                productivity=14,
                system_apps=12,
                advanced_apps=9,
                system_and_interface=8,
                file_management=6,
            ),
        )
        self.assertEqual(
            totals(study),
            dict(trials=49, metric="passes", **{"lexmount-cua": 46, "openjiuwen": 42}),
        )
        self.assertEqual(snap["performance"]["lexmount-cua"]["times"]["session"]["n"], 49)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "macarena.json"
            src.write_bytes(raw)
            out = root / "report"
            build(src, out)
            for lang in ("en", "zh"):
                home = (out / lang / "index.html").read_text(encoding="utf-8")
                self.assertIn("46/49 (93.9%)", home)
                self.assertIn("42/49 (85.7%)", home)
                self.assertIn("Lexmount", home)
                self.assertEqual((out / lang / "paired.json").read_bytes(), raw)

    def test_invalid_types_reused_traces_and_incomplete_rows_fail_closed(self):
        base = sample_study()
        first_run = lambda d: d["rows"][0]["runs"]["lexmount-cua"]  # noqa: E731
        for mutate in (
            lambda d: d.update(max_turns=True),
            lambda d: d.update(revision="0" * 40),
            lambda d: d["rows"].pop(),
            lambda d: first_run(d).update(score=True),
            lambda d: first_run(d).update(turns=61),
            lambda d: first_run(d).update(status="failed", score=1, upstream_score=1),
            lambda d: first_run(d).update(status="stopped", score=1, upstream_score=0),
            lambda d: first_run(d).update(status="max_turns", turns=10, score=1, upstream_score=1),
            lambda d: first_run(d).update(cache_read_tokens=999999),
            lambda d: d["rows"][0].update(prompt="Tampered task instruction"),
            lambda d: d["rows"][1]["runs"]["lexmount-cua"].update(
                trace=first_run(d)["trace"]
            ),
        ):
            broken = deepcopy(base)
            mutate(broken)
            with self.assertRaises(ValueError):
                Study(json.dumps(broken).encode("utf-8"))

    def test_report_escapes_html_metadata_and_derives_findings_from_cohort(self):
        from bs4 import BeautifulSoup

        items = macarena.inventory()
        malicious_name = "</title><script>alert(3)</script><img src=x onerror=alert(4)>"
        custom = dict(
            edition="macarena-1",
            source=macarena.SOURCE,
            revision=macarena.REVISION,
            model="<img src=x onerror=alert(1)>",
            reasoning_effort="<script>alert(2)</script>",
            max_turns=25,
            timeout_s=600,
            products={
                "custom-agent": {
                    "name": malicious_name,
                    "revision": "1111111111111111111111111111111111111111",
                    "repository": "https://github.com/example/custom-agent",
                },
                "peer-agent": {
                    "name": "Peer & <Co>",
                    "revision": "2222222222222222222222222222222222222222",
                },
            },
            rows=[
                dict(
                    id=item["id"],
                    category=item["category"],
                    task_sha256=item["sha256"],
                    prompt=item["prompt"],
                    runs={
                        "custom-agent": dict(
                            score=0,
                            upstream_score=0,
                            status="timeout",
                            turns=10,
                            actions=15,
                            elapsed_ms=605000,
                            input_tokens=10000,
                            cache_read_tokens=5000,
                            output_tokens=500,
                            trace=f"{idx + 5001:064x}",
                        ),
                        "peer-agent": dict(
                            score=1 if idx == 0 else 0,
                            upstream_score=1 if idx == 0 else 0,
                            status="completed",
                            turns=8,
                            actions=11,
                            elapsed_ms=120000,
                            input_tokens=9000,
                            cache_read_tokens=4000,
                            output_tokens=400,
                            trace=f"{idx + 6001:064x}",
                        ),
                    },
                )
                for idx, item in enumerate(items)
            ],
        )
        raw_custom = json.dumps(custom).encode("utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "custom.json"
            src.write_bytes(raw_custom)
            out = root / "report"
            build(src, out)
            for lang in ("en", "zh"):
                # Raw data values in paired.json remain completely untouched.
                saved_json = json.loads((out / lang / "paired.json").read_bytes())
                self.assertEqual(saved_json["products"]["custom-agent"]["name"], malicious_name)
                for html_file in sorted((out / lang).glob("*.html")):
                    text = html_file.read_text(encoding="utf-8")
                    self.assertNotIn("<img src=x", text, html_file.name)
                    self.assertNotIn("<script>alert(", text, html_file.name)
                    self.assertNotIn("&amp;lt;", text, html_file.name)
                    doc = BeautifulSoup(text, "html.parser")
                    self.assertEqual(doc.find_all("img"), [], html_file.name)
                    # Only shell.HEAD_SCRIPT (inline theme bootstrap) and ../explorer.js may exist.
                    self.assertEqual(len(doc.find_all("script")), 2, html_file.name)
                    self.assertIsNotNone(doc.title, html_file.name)
                    self.assertIn(malicious_name, doc.title.get_text(), html_file.name)
                home = (out / lang / "index.html").read_text(encoding="utf-8")
                self.assertIn(
                    "&lt;/title&gt;&lt;script&gt;alert(3)&lt;/script&gt;&lt;img src=x onerror=alert(4)&gt;",
                    home,
                )
                findings = (out / lang / "findings.html").read_text(encoding="utf-8")
                self.assertIn("0/49 (0.0%)", findings)
                self.assertIn("&lt;img src=x onerror=alert(1)&gt;", findings)
                self.assertNotIn("openJiuwen", findings)
                self.assertNotIn("deepseek-harness", findings)
                self.assertNotIn("NVIDIA NOCA", findings)

    def test_export_to_report_escapes_product_headers_without_double_escaping(self):
        import hashlib

        from bs4 import BeautifulSoup

        from livestage import macarena_results

        items = macarena.inventory()
        xss_name = "<img src=x onerror=alert(9)><script>alert(8)</script>"
        profile = {
            "model": "deepseek-v4.1-flash-1214",
            "reasoning_effort": "high",
            "max_turns": 60,
            "timeout_s": 1800,
        }
        prod_meta = {
            "name": xss_name,
            "revision": "3333333333333333333333333333333333333333",
            "repository": "https://github.com/example/xss-agent",
        }
        plan_data = {
            "release": macarena.EDITION,
            "revision": macarena.REVISION,
            "source": macarena.SOURCE,
            "tasks_verified": True,
            "products": ["xss-agent"],
            "overrides": sorted(macarena.overrides()),
            "trials": [
                {
                    "id": item["id"],
                    "category": item["category"],
                    "path": item["path"],
                    "sha256": item["sha256"],
                    "prompt": item["prompt"],
                }
                for item in items
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cohort = root / "cohort"
            cohort.mkdir()
            (cohort / "plan.json").write_text(json.dumps(plan_data), encoding="utf-8")
            (cohort / "profile.json").write_text(json.dumps(profile), encoding="utf-8")
            (cohort / "products.json").write_text(
                json.dumps({"xss-agent": prod_meta}), encoding="utf-8"
            )
            for idx, item in enumerate(items):
                tdir = cohort / "runs/xss-agent" / item["id"] / "attempt-1"
                tdir.mkdir(parents=True)
                tok = f"xss-tok-{idx}"
                (tdir / "adapter_request.json").write_text(
                    json.dumps(
                        {
                            "product": "xss-agent",
                            "product_name": xss_name,
                            "product_revision": prod_meta["revision"],
                            "product_repository": prod_meta["repository"],
                            "task_id": item["id"],
                            "instruction": item["prompt"],
                            "trial_token": tok,
                            **profile,
                        }
                    ),
                    encoding="utf-8",
                )
                prov_bytes = json.dumps(
                    {
                        "product": "xss-agent",
                        "task_id": item["id"],
                        "trial_token": tok,
                        "proxy_configured": True,
                        "base_path": "/v1",
                        "expected_model": profile["model"],
                        "expected_reasoning_effort": profile["reasoning_effort"],
                        "accepted_count": 1,
                        "rejected_count": 0,
                        "requests": [
                            {
                                "seq": 1,
                                "method": "POST",
                                "path": "/v1/chat/completions",
                                "accepted": True,
                                "model": profile["model"],
                                "reasoning_effort": profile["reasoning_effort"],
                                "body_sha256": "c" * 64,
                                "status_code": 200,
                                "response_valid": True,
                                "response_sha256": "d" * 64,
                            }
                        ],
                    }
                ).encode("utf-8")
                (tdir / "provider_requests.json").write_bytes(prov_bytes)
                (tdir / "start.png").write_bytes(b"png")
                (tdir / "final.png").write_bytes(b"png")
                shot_sha = hashlib.sha256(b"png").hexdigest()
                ov_entry = macarena.overrides().get(item["id"])
                has_eval_ov = bool(ov_entry and "evaluator" in ov_entry)
                sc = 1 if has_eval_ov else 0
                grader_bytes = json.dumps(
                    {
                        "product": "xss-agent",
                        "task_id": item["id"],
                        "trial_token": tok,
                        "task_sha256": item["sha256"],
                        "override_type": ov_entry.get("override_type") if ov_entry else None,
                        "has_evaluator_override": has_eval_ov,
                        "graded": True,
                        "forced_zero": False,
                        "raw_upstream_score": 0,
                        "raw_verified_score": sc,
                        "score": sc,
                        "upstream_score": 0,
                    }
                ).encode("utf-8")
                (tdir / "grader_result.json").write_bytes(grader_bytes)
                ev_bytes = json.dumps(
                    {
                        "product": "xss-agent",
                        "task_id": item["id"],
                        "trial_token": tok,
                        "provider_requests_sha256": hashlib.sha256(prov_bytes).hexdigest(),
                        "start_screenshot_sha256": shot_sha,
                        "final_screenshot_sha256": shot_sha,
                        "grader_result_sha256": hashlib.sha256(grader_bytes).hexdigest(),
                        "status": "completed",
                        "turns": 5,
                        "actions": 8,
                        "elapsed_ms": 10000,
                        "input_tokens": 2000,
                        "cache_read_tokens": 1000,
                        "output_tokens": 100,
                    }
                ).encode("utf-8")
                (tdir / "agent_result.json").write_bytes(ev_bytes)
                rec_bytes = json.dumps(
                    {
                        "release": macarena.EDITION,
                        "product": "xss-agent",
                        "product_meta": prod_meta,
                        "profile": profile,
                        "id": item["id"],
                        "category": item["category"],
                        "task_sha256": item["sha256"],
                        "status": "completed",
                        "trace_dir": "attempt-1",
                        "trial": {
                            "score": sc,
                            "upstream_score": 0,
                            "status": "completed",
                            "turns": 5,
                            "actions": 8,
                            "elapsed_ms": 10500,
                            "input_tokens": 2000,
                            "cache_read_tokens": 1000,
                            "output_tokens": 100,
                            "trace": hashlib.sha256(ev_bytes).hexdigest(),
                        },
                    }
                ).encode("utf-8")
                (tdir / "result.json").write_bytes(rec_bytes)
                (tdir.parent / "result.json").write_bytes(rec_bytes)

            exported = macarena_results.export(cohort)
            src = root / "exported.json"
            src.write_text(json.dumps(exported), encoding="utf-8")
            out = root / "report"
            build(src, out)
            for lang in ("en", "zh"):
                for html_file in sorted((out / lang).glob("*.html")):
                    text = html_file.read_text(encoding="utf-8")
                    self.assertNotIn("<img src=x", text, html_file.name)
                    self.assertNotIn("<script>alert(", text, html_file.name)
                    self.assertNotIn("&amp;lt;", text, html_file.name)
                    doc = BeautifulSoup(text, "html.parser")
                    self.assertEqual(doc.find_all("img"), [], html_file.name)
                    self.assertEqual(len(doc.find_all("script")), 2, html_file.name)
                for page_with_header in ("index.html", "findings.html", "data.html", "review.html"):
                    doc = BeautifulSoup(
                        (out / lang / page_with_header).read_text(encoding="utf-8"),
                        "html.parser",
                    )
                    th_texts = [th.get_text() for th in doc.find_all("th")]
                    self.assertIn(xss_name, th_texts, page_with_header)
