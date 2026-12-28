import gzip
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import fighting

NOW = datetime(2026, 12, 26, 12, tzinfo=timezone.utc)


def day_file(root, day, body):
    store = Path(root) / "cases"
    store.mkdir(parents=True, exist_ok=True)
    full = {"open": {}, "loot": {}, "dis": {}, "craft": {}, "craftr": {}, "players": {}}
    full.update(body)
    with gzip.open(store / f"{day}.json.gz", "wt", encoding="utf-8") as f:
        json.dump(full, f)


GEAR = {"helmet4": {"rolls": {"armor=40": {"price": 30.0}}, "level": 25.0},
        "knife": {"level": 0.5}, "pickaxe2": {"level": 3.0}}
PAY = {"users": {"ann": {"country": "uk"}, "bob": {"country": "uk"}, "cat": {"country": "fr"}},
       "commodities": {"scraps": {"price": 0.1}}}


class Fighting(unittest.TestCase):
    def test_only_battle_gear_at_a_third_of_the_scraps_is_worn_out(self):
        self.assertTrue(fighting.worn_out("helmet4", 2, 108))      # 54 each: 2 x 3^3
        self.assertFalse(fighting.worn_out("helmet4", 2, 324))     # 162 each: dismantled by hand
        self.assertTrue(fighting.worn_out("knife", 3, 6))          # tier 1 weapon: 2 each
        self.assertFalse(fighting.worn_out("pickaxe2", 1, 6))      # a tool, not battle gear
        self.assertFalse(fighting.worn_out("helmet4", 0, 0))

    def test_summed_by_country_and_day_with_unnamed_under_none(self):
        with tempfile.TemporaryDirectory() as root:
            day_file(root, "2026-12-26", {
                "loot": {"helmet4": {"armor=40": 3}, "knife": {"": 2}},
                "players": {
                    "ann": {"lc": {"helmet4": 1}, "dr": {"helmet4": {"armor=40": [2, 108.0]}}},
                    "bob": {"lc": {"knife": 2}, "dr": {"helmet4": {"armor=40": [1, 162.0]}}},   # by hand: not worn
                    "cat": {"dr": {"pickaxe2": {"x=1": [1, 6.0]}}},                              # a tool: nothing
                    "zed": {"lc": {"helmet4": 2}},
                }})
            body = fighting.build(root, {**PAY, "commodities": {**PAY["commodities"], "knife": {"price": 0.5}}}, GEAR, NOW)
        self.assertEqual(body["days"][0], "2026-12-13")             # from the start date, not 30 days back
        self.assertEqual(body["days"][-1], "2026-12-26")
        self.assertEqual(body["columns"], fighting.COLUMNS)
        uk = body["countries"]["uk"][-1]
        self.assertEqual(uk[:2], [2, 3])                 # two looters, three items
        self.assertAlmostEqual(uk[2], 30.0 + 2 * 0.5)    # helmet at its rolls' price, knives at market
        self.assertEqual(uk[3:5], [1, 2])                # only ann's helmets were worn out
        self.assertAlmostEqual(uk[5], 60.0)
        self.assertAlmostEqual(uk[6], 108 * 0.1)
        self.assertEqual(uk[7], 1)                       # ann wore out purple: one active war build
        self.assertAlmostEqual(uk[8], 60.0 - 108 * 0.1)  # tier 4, after scrap
        self.assertEqual(uk[9:11], [0.0, 0.0])
        self.assertNotIn("fr", body["countries"])
        self.assertEqual(body["countries"]["none"][-1][:3], [1, 2, 60.0])

    def test_tiers_by_the_highest_armour_worn_out_game_wide(self):
        gear = {**GEAR, "helmet2": {"rolls": {"armor=10": {"price": 2.0}}, "level": 5.0}}
        with tempfile.TemporaryDirectory() as root:
            day_file(root, "2026-12-26", {
                "loot": {"knife": {"": 9}},
                "players": {
                    # helmets of tier 2 and 4: counts under tier 4, both pieces in its gear
                    "ann": {"lc": {"knife": 4}, "dr": {"helmet4": {"armor=40": [1, 54.0]}, "helmet2": {"armor=10": [1, 6.0]}}},
                    "bob": {"lc": {"knife": 1}, "dr": {"helmet2": {"armor=10": [2, 12.0]}}},
                    "cat": {"lc": {"knife": 4}, "dr": {"knife": {"": [1, 2.0]}}},       # a weapon only: no armour tier
                    "zed": {"dr": {"helmet2": {"armor=10": [1, 6.0]}}},                 # unnamed still counts game-wide
                }})
            body = fighting.build(root, {**PAY, "commodities": {**PAY["commodities"], "knife": {"price": 0.5}}}, gear, NOW)
        self.assertEqual(body["tier_columns"], fighting.TIER_COLUMNS)
        self.assertEqual(len(body["tiers"]), len(body["days"]))
        day = body["tiers"][-1]
        self.assertEqual(len(day), 6)
        self.assertEqual(day[3], [1, 2, 32.0, 4, 2.0])          # ann: tier 4, two pieces, 30 + 2 gold, 4 knives
        self.assertEqual(day[1], [2, 3, 6.0, 1, 0.5])           # bob and zed: tier 2
        self.assertEqual([r[0] for r in day], [0, 2, 0, 1, 0, 0])
        self.assertEqual(body["tiers"][0], [[0, 0, 0.0, 0, 0.0]] * 6)

    def test_casual_gear_is_not_counted_as_a_war_build(self):
        with tempfile.TemporaryDirectory() as root:
            day_file(root, "2026-12-26", {"players": {
                "ann": {"dr": {"knife": {"": [3, 6.0]}}},                                   # tier 1 only
                "bob": {"dr": {"tank": {"": [1, 162.0]}, "knife": {"": [1, 2.0]}}},         # a tank is tier 5
            }})
            uk = fighting.build(root, PAY, {**GEAR, "tank": {"level": 40.0}}, NOW)["countries"]["uk"][-1]
        self.assertEqual(uk[3], 2)
        self.assertEqual(uk[7], 1)
        self.assertAlmostEqual(uk[9], 40.0 - 16.2)
        self.assertAlmostEqual(uk[8], 0.0)

    def test_thirty_days_once_past_the_start(self):
        with tempfile.TemporaryDirectory() as root:
            body = fighting.build(root, PAY, GEAR, datetime(2027, 3, 1, tzinfo=timezone.utc))
        self.assertEqual(len(body["days"]), fighting.DAYS)
        self.assertEqual(body["days"][-1], "2027-03-01")

    def test_unnamed_lists_busiest_fighters_without_a_country(self):
        with tempfile.TemporaryDirectory() as root:
            day_file(root, "2026-12-26", {"players": {
                "ann": {"lc": {"knife": 9}},
                "zed": {"lc": {"knife": 1}},
                "yan": {"dr": {"knife": {"": [5, 10.0]}}},
                "xia": {"dr": {"knife": {"": [5, 30.0]}}},   # dismantled by hand: not a fighter sign
            }})
            got = fighting.unnamed(root, PAY["users"], NOW)
        self.assertEqual(got, ["yan", "zed"])


if __name__ == "__main__":
    unittest.main()
