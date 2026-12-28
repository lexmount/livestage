import csv
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from livestage import macarena

ROOT = Path(__file__).resolve().parents[1]
MACARENA_SCRIPTS = ROOT / "scripts/macarena"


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

    def test_resume_preserves_terminal_failures_and_retries_infra_errors(self):
        items = macarena.inventory()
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

            # Write a completed zero-score failure for task 0: must NOT be scheduled again.
            t0 = runs / "lexmount-cua" / first["id"] / "attempt-1"
            t0.mkdir(parents=True)
            agent_raw = b'{"status":"failed","turns":60}'
            (t0 / "agent_result.json").write_bytes(agent_raw)
            (t0 / "start.png").write_bytes(b"png")
            (t0 / "final.png").write_bytes(b"png")
            rec0 = dict(
                release=macarena.EDITION,
                product="lexmount-cua",
                id=first["id"],
                category=first["category"],
                task_sha256=first["sha256"],
                trace_dir="attempt-1",
                trial=dict(
                    score=0,
                    upstream_score=0,
                    status="max_turns",
                    turns=60,
                    actions=25,
                    elapsed_ms=320000,
                    input_tokens=50000,
                    cache_read_tokens=40000,
                    output_tokens=1500,
                    trace=hashlib.sha256(agent_raw).hexdigest(),
                ),
            )
            (t0 / "result.json").write_text(json.dumps(rec0))
            (t0.parent / "result.json").write_text(json.dumps(rec0))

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
                )
            )

            todo = macarena.pending(
                plan_data,
                runs,
                "lexmount-cua",
                [first["id"], second["id"], third["id"]],
            )
            self.assertEqual(todo, [second["id"], third["id"]])

            # Tampering with saved evidence must fail closed.
            (t0 / "agent_result.json").write_bytes(b'{"tampered":true}')
            with self.assertRaisesRegex(ValueError, "Tampered"):
                macarena.pending(plan_data, runs, "lexmount-cua", [first["id"]])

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

    def test_export_reads_non_default_product_cohort_without_mutation(self):
        from livestage import macarena_results

        items = macarena.inventory()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "cohort"
            out.mkdir()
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
            (out / "products.json").write_text(
                json.dumps(
                    {
                        "openjiuwen": {
                            "name": "openJiuwen",
                            "revision": "41f28a14943074793dea3c267b9be704c22058ad",
                            "repository": "https://github.com/openJiuwen-ai/computer-use",
                        }
                    }
                )
            )
            for idx, item in enumerate(items):
                tdir = out / "runs/openjiuwen" / item["id"] / "attempt-1"
                tdir.mkdir(parents=True)
                raw = f'{{"idx":{idx}}}'.encode()
                (tdir / "agent_result.json").write_bytes(raw)
                (tdir / "start.png").write_bytes(b"png")
                (tdir / "final.png").write_bytes(b"png")
                rec = dict(
                    release=macarena.EDITION,
                    product="openjiuwen",
                    id=item["id"],
                    category=item["category"],
                    task_sha256=item["sha256"],
                    trace_dir="attempt-1",
                    trial=dict(
                        score=1 if idx % 2 == 0 else 0,
                        upstream_score=1 if idx % 2 == 0 else 0,
                        status="completed",
                        turns=12,
                        actions=20,
                        elapsed_ms=45000,
                        input_tokens=20000,
                        cache_read_tokens=15000,
                        output_tokens=800,
                        trace=hashlib.sha256(raw).hexdigest(),
                    ),
                )
                encoded = json.dumps(rec).encode("utf-8")
                (tdir / "result.json").write_bytes(encoded)
                (tdir.parent / "result.json").write_bytes(encoded)

            exported = macarena_results.export(out)
            self.assertEqual(list(exported["products"]), ["openjiuwen"])
            self.assertEqual(len(exported["rows"]), 49)
            self.assertEqual((out / "plan.json").read_bytes(), plan_bytes)
