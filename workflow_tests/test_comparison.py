import unittest
from types import SimpleNamespace

from livestage.comparison import compare


class ReleaseTests(unittest.TestCase):
    def test_keep_unfinished_and_zero_grades_and_the_other_agent(self):
        reference = SimpleNamespace(
            digest="approved",
            kind="browser",
            rows=[dict(id=str(i), arm="typed") for i in range(3)],
            snapshot=lambda: dict(samples=[dict(skydive=True) for _ in range(3)], performance={}),
        )
        records = {
            f"typed/{i}": dict(trace=f"{i:064x}", raw=v, done=v is not None, elapsed_ms=i)
            for i, v in enumerate((1, 0, None))
        }
        section = dict(baseline="approved", records=records)
        result = compare(reference, section)
        self.assertEqual([r["freefall"] for r in result["samples"]], [True, False, False])
        self.assertTrue(all(r["skydive"] for r in result["samples"]))
        self.assertEqual(result["performance"]["freefall"]["times"]["typed"]["n"], 3)
        with self.assertRaises(ValueError):
            compare(reference, dict(section, baseline="changed"))
        with self.assertRaises(ValueError):
            compare(reference, dict(section, records={**records, "typed/1": records["typed/0"]}))
        records["typed/3"] = records.pop("typed/2")
        with self.assertRaises(ValueError):
            compare(reference, section)
