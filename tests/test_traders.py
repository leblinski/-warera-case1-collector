import gzip
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import traders

NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


def day(path, date, rows, users, items=('steel',)):
    cols = ["item", "unit_price", "second_of_day", "quantity", "seconds_on_market", "seller", "buyer", "id", "seller_for", "buyer_for"]
    rec = {"date": date, "items": list(items), "users": users, "columns": cols, "sales": rows}
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as h:
        json.dump(rec, h)


class Traders(unittest.TestCase):
    def test_matches_sales_to_earlier_buys_and_labels_producers(self):
        users = ["alice", "bob", "factory", "mkt"]
        rows = []
        # alice: 12 round trips, buys at 1.0 from mkt and sells at 1.1 to mkt; one losing sale at 0.9
        for i in range(12):
            rows.append([0, 1.0, 100 + i * 10, 10, 0, 3, 0, f"b{i}", None, None])
            rows.append([0, 1.1 if i else 0.9, 105 + i * 10, 10, 0, 0, 3, f"s{i}", None, None])
        # factory only sells (no buys): a producer, not a trader
        for i in range(5):
            rows.append([0, 1.0, 400 + i, 50, 0, 2, 1, f"f{i}", None, None])
        # bob buys for his country: left out
        rows.append([0, 1.0, 500, 5, 0, 3, 1, "c1", None, "c:uk"])
        with tempfile.TemporaryDirectory() as tmp:
            day(Path(tmp, "trades", "2026-11-30.json.gz"), "2026-11-30", rows, users)
            overall, goods, everyone = traders.build(tmp, {"commodities": {}}, NOW)
            by = {r["id"]: r for r in goods["steel"]["traders"]}
            a = by["alice"]
            self.assertEqual((a["sales"], a["wins"]), (12, 11))
            self.assertAlmostEqual(a["profit"], 11 * 1.0 - 1.0, places=6)   # 11 x +1 and one -1
            self.assertAlmostEqual(a["win_rate"], 11 / 12, places=3)
            self.assertTrue(by["factory"]["producer"])
            self.assertEqual(by["bob"]["bought"], 250)                         # the country buy is not his
            self.assertEqual(overall["top"][0]["id"], "alice")
            ids = [r[0] for r in everyone["rows"]]
            self.assertEqual(ids[0], "alice")                                  # ranked by profit
            self.assertIn("factory", ids)                                      # producers listed, flagged
            self.assertEqual(dict(zip(everyone["columns"], everyone["rows"][ids.index("factory")]))["producer"], 1)
            hours = goods["steel"]["hours"]["alice"]
            self.assertEqual(sum(h[1] for h in hours), 120)                 # every unit she bought
            self.assertEqual(sum(h[3] for h in hours), 120)                 # and sold
            self.assertAlmostEqual(hours[0][2], 1.0)                           # at the price she paid

    def test_win_rate_needs_enough_sales(self):
        rows = [[0, 1.0, 10, 1, 0, 1, 0, "b", None, None], [0, 2.0, 20, 1, 0, 0, 1, "s", None, None]]
        with tempfile.TemporaryDirectory() as tmp:
            day(Path(tmp, "trades", "2026-11-30.json.gz"), "2026-11-30", rows, ["a", "m"])
            _, goods, _ = traders.build(tmp, {"commodities": {}}, NOW)
            self.assertIsNone({r["id"]: r for r in goods["steel"]["traders"]}["a"]["win_rate"])


if __name__ == "__main__":
    unittest.main()
