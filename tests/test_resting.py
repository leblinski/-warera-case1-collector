import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import resting

NOW = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)


class Resting(unittest.TestCase):
    def test_thin_level_fills_and_is_recomputed_after_a_new_version(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d); books = d / 'books'; books.mkdir(); pub = d / 'pub'; pub.mkdir(); arch = d / 'arch'; arch.mkdir()
            t0 = NOW - timedelta(days=3)
            snaps = [json.dumps({'t': (t0 + timedelta(hours=h)).isoformat().replace('+00:00', 'Z'),
                                 'paper': {'b': [[0.200, 10], [0.199, 5], [0.198, 5], [0.197, 5], [0.195, 5], [0.192, 5]],
                                           'a': [[0.201, 10], [0.202, 5], [0.203, 5], [0.204, 5], [0.206, 5], [0.209, 5]]}})
                     for h in range(0, 72, 4)]
            (books / f'{t0.date().isoformat()}.jsonl').write_text('\n'.join(snaps))
            trades = [{'sold_at': (t0 + timedelta(minutes=10 * m)).isoformat().replace('+00:00', 'Z'),
                       'unit_price': 0.190 + (m % 20) * 0.001, 'quantity': 50, 'seller_id': 'a', 'buyer_id': 'b'}
                      for m in range(0, 72 * 6)]
            pay = {'commodities': {'paper': {'trades': trades}}}
            (pub / 'updates.json').write_text(json.dumps({'version': '1.0'}))
            resting.write_resting(pub, arch, books, pay, NOW)
            body = json.loads((pub / 'resting.json').read_text())
            self.assertGreater(body['cases'], 0)
            self.assertEqual(body['game_version'], '1.0')
            cell = body['table']['buy']['00']
            self.assertGreater(cell[1], 0.5)                      # thin and empty fills
            self.assertEqual(body['size_h'], resting.SIZE_H)
            self.assertEqual(len(cell), 6)                        # ... with the first unit's wait too
            self.assertEqual(body['goods']['paper']['buy']['cells']['00'][0], cell[0])   # one good: per-good = pooled
            first = body['generated_at']
            resting.write_resting(pub, arch, books, pay, NOW + timedelta(hours=2))
            self.assertEqual(json.loads((pub / 'resting.json').read_text())['generated_at'], first)   # same day: kept
            (pub / 'updates.json').write_text(json.dumps({'version': '1.1'}))
            resting.write_resting(pub, arch, books, pay, NOW + timedelta(hours=3))
            self.assertEqual(json.loads((pub / 'resting.json').read_text())['game_version'], '1.1')  # new version: redone


if __name__ == '__main__':
    unittest.main()
