import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import levels  # noqa: E402
import valuation  # noqa: E402

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)


def key(attack):
    return json.dumps({"skills": {"attack": attack}}, sort_keys=True)


def sale(attack, price, hours_ago, eligible=True, seconds=60):
    return {"roll_key": key(attack), "unit_price": price, "eligible_for_comps": eligible,
            "time_to_sell_seconds": seconds,
            "sold_at": (NOW - timedelta(hours=hours_ago)).isoformat()}


def build(transactions, gear=None):
    payload = {"categories": {"jet": {
        "rolls": {key(1): {"selected": {"median": 10.0}}, key(2): {"selected": None, "fallback_48h": {"median": 20.0}}},
        "transactions": transactions}}}
    return levels.build_levels(payload, NOW, gear, lambda stored, code: stored,
                               lambda tx: tx["time_to_sell_seconds"] > 48 * 3600,
                               lambda s: datetime.fromisoformat(s), valuation.roll_key)


class Levels(unittest.TestCase):
    def test_level_is_the_median_ratio_per_window(self):
        out = build([sale(1, 11, 0.5), sale(2, 22, 0.5), sale(1, 9, 5)])["jet"]
        self.assertEqual(out["1"]["auto"], [1.1, 2])
        self.assertEqual(out["3"]["auto"], [1.1, 2])
        self.assertEqual(out["6"]["auto"], [1.1, 3])

    def test_stale_ineligible_unpriced_and_old_sales_do_not_count(self):
        out = build([sale(1, 12, 0.5), sale(1, 99, 0.5, seconds=60 * 3600), sale(1, 99, 0.5, eligible=False),
                     sale(3, 99, 0.5), sale(1, 99, 7)])["jet"]
        self.assertEqual(out["6"]["auto"], [1.2, 1])

    def test_best_reads_the_fit_and_falls_back_to_auto(self):
        gear = {"jet": {"rolls": {valuation.roll_key({"attack": 1}): {"price": 12.0}}}}
        out = build([sale(1, 12, 0.5), sale(2, 20, 0.5)], gear)["jet"]
        self.assertEqual(out["1"]["best"], [1.0, 2])

    def test_a_piece_with_no_recent_sale_is_absent(self):
        self.assertEqual(build([sale(1, 10, 9)]), {})


if __name__ == "__main__":
    unittest.main()
