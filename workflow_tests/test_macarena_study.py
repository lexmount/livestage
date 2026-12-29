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
                prompt=f"Complete MacArena task {idx + 1}",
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
            lambda d: first_run(d).update(cache_read_tokens=999999),
            lambda d: d["rows"][1]["runs"]["lexmount-cua"].update(
                trace=first_run(d)["trace"]
            ),
        ):
            broken = deepcopy(base)
            mutate(broken)
            with self.assertRaises(ValueError):
                Study(json.dumps(broken).encode("utf-8"))

    def test_report_escapes_html_metadata_and_derives_findings_from_cohort(self):
        items = macarena.inventory()
        custom = dict(
            edition="macarena-1",
            source=macarena.SOURCE,
            revision=macarena.REVISION,
            model='<img src=x onerror=alert(1)>',
            reasoning_effort='<script>alert(2)</script>',
            max_turns=25,
            timeout_s=600,
            products={
                "custom-agent": {
                    "name": "Custom Agent <v1>",
                    "revision": "1111111111111111111111111111111111111111",
                    "repository": "https://github.com/example/custom-agent",
                }
            },
            rows=[
                dict(
                    id=item["id"],
                    category=item["category"],
                    task_sha256=item["sha256"],
                    prompt=f"Task {idx + 1}",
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
                        )
                    },
                )
                for idx, item in enumerate(items)
            ],
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "custom.json"
            src.write_text(json.dumps(custom), encoding="utf-8")
            out = root / "report"
            build(src, out)
            for lang in ("en", "zh"):
                for html_file in (out / lang).glob("*.html"):
                    text = html_file.read_text(encoding="utf-8")
                    self.assertNotIn("<img src=x", text)
                    self.assertNotIn("<script>alert(2)</script>", text)
                findings = (out / lang / "findings.html").read_text(encoding="utf-8")
                self.assertIn("0/49 (0.0%)", findings)
                self.assertIn("Custom Agent &lt;v1&gt;", findings)
                self.assertIn("&lt;img src=x onerror=alert(1)&gt;", findings)
                self.assertNotIn("openJiuwen", findings)
                self.assertNotIn("deepseek-harness", findings)
                self.assertNotIn("NVIDIA NOCA", findings)
                self.assertNotIn("all 14", findings)
                self.assertNotIn("all 9", findings)
