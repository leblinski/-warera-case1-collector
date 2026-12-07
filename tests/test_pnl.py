import unittest
from datetime import datetime, timedelta, timezone

import pnl
import traders

NOW = datetime(2026, 12, 4, 12, 30, tzinfo=timezone.utc)
T = lambda h: (NOW - timedelta(hours=h)).timestamp()


class Pnl(unittest.TestCase):
    def test_trading_splits_24h_and_7d(self):
        sales = []
        traders.score([(T(100), 'iron', 1.0, 10, 'mkt', 'ann'), (T(50), 'iron', 2.0, 5, 'ann', 'mkt'),
                       (T(2), 'iron', 3.0, 5, 'ann', 'mkt'), (T(1), 'iron', 9.0, 5, 'zed', 'mkt')], sales=sales)
        body = pnl.build(NOW, sales, [], {})
        self.assertEqual(body['players']['ann'], [10, 15, 0, 0, 0, 0, 0, 0])
        self.assertNotIn('zed', body['players'])     # a sale with no buy behind it is not profit

    def test_old_sales_are_left_out(self):
        body = pnl.build(NOW, [('ann', T(24 * 8), 50.0), ('ann', T(30), 4.0)], [], {})
        self.assertEqual(body['players']['ann'], [0, 4, 0, 0, 0, 0, 0, 0])

    def test_crafting_by_hour(self):
        hours = {'bob': {'2026-12-04T11': 7.0, '2026-12-03T13': 3.0, '2026-12-03T12': 100.0, '2026-11-20T10': 999.0}}
        body = pnl.build(NOW, [], [], hours)
        self.assertEqual(body['players']['bob'], [0, 0, 10, 110, 0, 0, 0, 0])

    def test_treasury_by_country(self):
        body = pnl.build(NOW, [], [('c:pl', T(3), 12.4), ('c:pl', T(48), -30.0), ('m:x', T(3), 5.0)], {})
        self.assertEqual(body['countries'], {'pl': [12, -18]})

    def test_treasury_fills_take_only_country_labels(self):
        fills = traders.load_fills('/nonexistent', {'commodities': {'iron': {'trades': [
            {'sold_at': NOW.isoformat(), 'unit_price': 1, 'quantity': 2, 'seller_id': 'ann', 'buyer_id': 'bob',
             'seller_for': 'c:pl', 'buyer_for': None},
            {'sold_at': NOW.isoformat(), 'unit_price': 1, 'quantity': 2, 'seller_id': 'cat', 'buyer_id': 'dan',
             'seller_for': 'm:u1', 'buyer_for': 'c:fr'}]}}}, NOW, treasury=True)
        self.assertEqual([(f[4], f[5]) for f in fills], [('c:pl', None), (None, 'c:fr')])
        own = traders.load_fills('/nonexistent', {'commodities': {'iron': {'trades': [
            {'sold_at': NOW.isoformat(), 'unit_price': 1, 'quantity': 2, 'seller_id': 'ann', 'buyer_id': 'bob',
             'seller_for': 'c:pl', 'buyer_for': None}]}}}, NOW)
        self.assertEqual([(f[4], f[5]) for f in own], [(None, 'bob')])


if __name__ == '__main__':
    unittest.main()
