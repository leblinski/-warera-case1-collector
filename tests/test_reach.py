import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import reach

NOW = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)


class Reach(unittest.TestCase):
    def test_a_big_bid_behind_the_best_is_followed(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d); books = d / 'books'; books.mkdir(); pub = d / 'pub'; (pub / 'candles').mkdir(parents=True)
            t0 = NOW - timedelta(hours=10)
            base = [[1.00, 10], [0.99, 10], [0.98, 10], [0.97, 10], [0.96, 10]]
            asks = [[1.01, 10], [1.02, 10]]
            lines = []
            for i in range(8):
                b = [list(x) for x in base]
                if i >= 1:
                    b.append([0.97, 500])                      # the big bid, 3 steps behind
                if i >= 2:
                    b.append([0.98, 7])                        # someone steps in front
                lines.append(json.dumps({'t': (t0 + timedelta(minutes=20 * i)).isoformat().replace('+00:00', 'Z'), 'paper': {'b': b, 'a': asks}}))
            (books / f'{NOW.date().isoformat()}.jsonl').write_text('\n'.join(lines))
            hours = [int((NOW - timedelta(hours=h)).timestamp()) // 3600 * 3600 for h in range(30, 0, -1)]
            bars = [[t, 1.0, 1.0, 0.99 if t < t0.timestamp() else 0.965, 1.0, 100, 100.0, 5] for t in hours]
            (pub / 'candles' / 'paper.json').write_text(json.dumps({'columns': ['t', 'open', 'high', 'low', 'close', 'quantity', 'gold', 'trades'], 'bars': bars}))
            body = reach.build(pub, books, NOW)
            big = body['goods']['paper']['big']
            n, r3, r6, r24, j1, j3 = sum((v for v in big.values()), [])[:6] if len(big) == 1 else list(big.values())[0]
            self.assertEqual(n, 1)
            self.assertEqual(j1, 1)
            self.assertEqual(r3, 1)


if __name__ == '__main__':
    unittest.main()
