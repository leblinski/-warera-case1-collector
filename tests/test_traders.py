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


def opened(path, players):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as h:
        json.dump({"players": players}, h)


class Openings(unittest.TestCase):
    """Cases a trader opened are not there to sell: they use up the oldest buys first."""
    def run_case(self, players_by_day, backfill=None):
        users = ["ex", "mkt"]
        rows_30 = [[0, 3.8, 3600, 100, 0, 1, 0, "b1", None, None]]                 # 01:00 buys 100 @ 3.8
        rows_1 = [[0, 4.0, 10 * 3600, 50, 0, 1, 0, "b2", None, None],           # 10:00 buys 50 @ 4.0
                  [0, 4.1, 11 * 3600, 80, 0, 0, 1, "s1", None, None]]           # 11:00 sells 80 @ 4.1
        with tempfile.TemporaryDirectory() as tmp:
            day(Path(tmp, "trades", "2026-11-30.json.gz"), "2026-11-30", rows_30, users, ("case1",))
            day(Path(tmp, "trades", "2026-12-01.json.gz"), "2026-12-01", rows_1, users, ("case1",))
            for d, players in players_by_day.items():
                opened(Path(tmp, "cases", d + ".json.gz"), players)
            if backfill:
                Path(tmp, "cases").mkdir(exist_ok=True)
                Path(tmp, "cases", "backfill.json").write_text(json.dumps(backfill))
            sales = []
            _, goods, _ = traders.build(tmp, {"commodities": {}}, NOW, sales=sales)
            return {r["id"]: r for r in goods["case1"]["traders"]}["ex"], sales

    def test_no_openings_matches_the_old_buys(self):
        ex, sales = self.run_case({})
        self.assertAlmostEqual(ex["profit"], 80 * 0.3, places=6)

    def test_openings_by_the_hour_use_up_the_oldest_buys(self):
        # 60 opened at 02:00 on 30 Nov: the sale takes the other 40 @ 3.8, then 40 @ 4.0
        ex, sales = self.run_case({"2026-11-30": {"ex": {"o": {"case1": 60}, "oh": {"case1": {"02": 60}}}}})
        self.assertAlmostEqual(ex["profit"], 40 * 0.3 + 40 * 0.1, places=6)
        self.assertAlmostEqual(sum(g for _, _, g in sales), 16.0, places=6)    # what pnl.json adds up

    def test_an_opening_is_never_before_the_buy_in_its_hour(self):
        # opened at 10:xx, the hour of the second buy: it may come from that buy (oldest first anyway)
        ex, _ = self.run_case({"2026-12-01": {"ex": {"o": {"case1": 120}, "oh": {"case1": {"10": 120}}}}})
        # 100 @ 3.8 and 20 @ 4.0 opened; the sale finds 30 @ 4.0, under half of 80: not judged
        self.assertEqual(ex["sales"], 0)

    def test_days_without_hours_count_at_the_end_of_the_day(self):
        # 1 Dec, logged before hours were kept: the opening comes after that day's sale
        ex, _ = self.run_case({"2026-12-01": {"ex": {"o": {"case1": 60}}}})
        self.assertAlmostEqual(ex["profit"], 80 * 0.3, places=6)
        # but a day earlier it is taken off before the sale
        ex, _ = self.run_case({"2026-11-30": {"ex": {"o": {"case1": 60}}}})
        self.assertAlmostEqual(ex["profit"], 16.0, places=6)

    def test_drops_opened_change_nothing(self):
        # opened before anything was bought (drops, or cases from before the window)
        ex, _ = self.run_case({"2026-11-29": {"ex": {"o": {"case1": 500}, "oh": {"case1": {"23": 500}}}}})
        self.assertAlmostEqual(ex["profit"], 80 * 0.3, places=6)

    def test_a_backfill_from_the_game_replaces_the_archive_for_that_player(self):
        # the archive missed his 30 Nov openings; the backfill has them, by the hour
        ex, _ = self.run_case({"2026-11-30": {"ex": {"o": {"case1": 5}}}})
        self.assertAlmostEqual(ex["profit"], 80 * 0.3, places=6)          # only 5 taken off: 80 still @ 3.8
        back = {"players": {"ex": {"until": "2026-12-01", "case1": {"2026-11-30": {"02": 60}}}}}
        ex, _ = self.run_case({"2026-11-30": {"ex": {"o": {"case1": 5}}}}, back)
        self.assertAlmostEqual(ex["profit"], 16.0, places=6)               # 60, not 5 + 60
