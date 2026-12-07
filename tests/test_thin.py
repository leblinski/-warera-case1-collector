import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import thin

NOW = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)


def snap(t, bid_near, bid=0.200, ask=0.202):
    """A book whose buy side holds bid_near units within 1% of the best buy, and 1000 more further down."""
    return {'t': t.isoformat().replace('+00:00', 'Z'),
            'iron': {'b': [[bid, bid_near], [round(bid * 0.985, 4), 1000]], 'a': [[ask, 500], [round(ask * 1.005, 4), 500]]}}


class Thin(unittest.TestCase):
    def test_a_thin_top_before_each_fall_is_found_and_published(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d); books = d / 'books'; books.mkdir(); pub = d / 'pub'; pub.mkdir(); arch = d / 'arch'; arch.mkdir()
            t0 = NOW - timedelta(days=4)
            rows, bid = [], 0.200
            for k in range(4 * 24 * 4):                  # every 15 minutes for 4 days
                t = t0 + timedelta(minutes=15 * k)
                phase = k % 96                           # once a day: 3 h thin, then the best buy drops 2%
                near = 50 if phase < 12 else 400 + (k * 37) % 300
                if phase == 12:
                    bid = round(bid * 0.98, 4)
                elif phase == 60:
                    bid = round(bid / 0.98, 4)
                rows.append(snap(t, near, bid, round(bid * 1.01, 4)))
            by_day = {}
            for r in rows:
                by_day.setdefault(r['t'][:10], []).append(json.dumps(r))
            for day, lines in by_day.items():
                (books / f'{day}.jsonl').write_text('\n'.join(lines))
            trades = [{'sold_at': (t0 + timedelta(minutes=30 * m)).isoformat().replace('+00:00', 'Z'),
                       'unit_price': 0.195, 'quantity': 60, 'seller_id': 'a', 'buyer_id': 'b'} for m in range(4 * 48)]
            pay = {'commodities': {'iron': {'trades': trades}}}
            thin.write_thin(pub, arch, books, pay, NOW)
            body = json.loads((pub / 'thin.json').read_text())
            buy = body['goods']['iron']['buy']
            self.assertEqual(buy['band'], 0.01)
            self.assertEqual(buy['p10'], 50)                     # the thin readings are the bottom tenth
            self.assertGreater(buy['p50'], 300)
            self.assertGreater(buy['lift'], 3)                   # and came before the falls
            self.assertGreater(buy['auc'], 0.8)
            self.assertGreater(buy['flow_h'], 0)                 # trades under the mid: sold into the bids
            self.assertEqual(body['goods']['iron']['sell']['flow_h'], 0)
            self.assertTrue(body['complete'])
            first = body['generated_at']
            thin.write_thin(pub, arch, books, pay, NOW + timedelta(hours=3))
            self.assertEqual(json.loads((pub / 'thin.json').read_text())['generated_at'], first)   # same day: kept
            thin.write_thin(pub, arch, books, pay, NOW + timedelta(hours=25))
            self.assertNotEqual(json.loads((pub / 'thin.json').read_text())['generated_at'], first)  # next day: redone

    def test_too_little_history_publishes_nothing_for_the_good(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d); books = d / 'books'; books.mkdir(); pub = d / 'pub'; pub.mkdir(); arch = d / 'arch'; arch.mkdir()
            (books / '2026-12-07.jsonl').write_text('\n'.join(json.dumps(snap(NOW - timedelta(hours=h), 100)) for h in range(10, 0, -1)))
            thin.write_thin(pub, arch, books, {}, NOW)
            self.assertEqual(json.loads((pub / 'thin.json').read_text())['goods'], {})


if __name__ == '__main__':
    unittest.main()
