import unittest
from pathlib import Path

from livestage import games, singles


class SingleMethodTests(unittest.TestCase):
    def test_full_desktop_inventory_preserves_partial_credit(self):
        rows = []
        for i in range(1, 109):
            uid = f"{i:03}"
            group = (
                "selection"
                if uid in "013 038 044 052 015 048 001 076 090 033 009 095".split()
                else "pilot"
                if i in (2, 3, 4, 6)
                else "unseen"
            )
            rows.append(
                dict(
                    task=uid,
                    group=group,
                    seconds=1800,
                    status="timeout",
                    score=0.5,
                    actions=1,
                    turns=1,
                )
            )
        summary = singles.desktop(rows)
        self.assertEqual(summary["overall"], dict(mean=50, total=108, full=0))
        self.assertEqual(summary["unseen"]["total"], 92)
        for invalid in (rows[:-1], rows[:-1] + [rows[0]], rows[:-1] + [dict(rows[-1], score=True)]):
            with self.assertRaises(ValueError):
                singles.desktop(invalid)

    def test_text_inventory_counts_failures(self):
        rows = [
            dict(id=line.split()[0], passed=False, sha256="a" * 64)
            for line in Path("livestage/miniwob.tsv").read_text().splitlines()
        ]
        self.assertEqual(singles.typed(rows), 0)
        for invalid in (rows[:-1], rows[:-1] + [rows[0]], rows[:-1] + [dict(rows[-1], passed=1)]):
            with self.assertRaises(ValueError):
                singles.typed(invalid)

    def test_changed_level_invalidates_totals(self):
        levels = [
            dict(game=name, state="timeout", sec=games.limit(i), steps=0, far=0)
            for i, (name, _) in enumerate(games.GAMES, 1)
        ]
        levels[0]["far"] = 0.35
        levels[1].update(state="pass", sec=10, far=1, steps=8)
        data = dict(levels=levels, score=2.4, passed=1)
        self.assertEqual(singles.game_totals(data), dict(score=2.4, passed=1))
        for invalid in (
            dict(data, passed=2),
            dict(data, score=3),
            dict(data, levels=levels[:-1]),
            dict(data, levels=levels[:-1] + [levels[0]]),
        ):
            with self.assertRaises(ValueError):
                singles.game_totals(invalid)
        levels[1].update(state="timeout", sec=180, far=0)
        with self.assertRaises(ValueError):
            singles.game_totals(data)
