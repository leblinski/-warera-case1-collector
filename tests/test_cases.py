import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import cases

NOW = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)


def tx(i, kind, code, at, pid='ann', skills=None, scraps=None, case='case1'):
    raw = {'_id': f'x{i}', 'createdAt': at, 'buyerId': pid, 'sellerId': pid,
           'item': {'code': code, 'skills': skills or {'armor': 5}}}
    if kind == 'open':
        raw.update(itemCode=case, transactionType='openCase', quantity=1)
    else:
        raw.update(itemCode='scraps', quantity=scraps, transactionType=kind)
    return raw


class Feed:
    """Fake game: per stream, rows newest first, served 2 to a page."""
    def __init__(self, streams):
        self.streams, self.calls = streams, 0

    def __call__(self, proc, q):
        self.calls += 1
        key = q.get('itemCode') if q['transactionType'] == 'openCase' else q['transactionType']
        rows = self.streams.get(key, [])
        start = int(q.get('cursor') or 0)
        page = rows[start:start + 2]
        return {'items': page, 'nextCursor': str(start + 2) if start + 2 < len(rows) else None}


class Cases(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.arch, self.pub = Path(self.tmp.name) / 'a', Path(self.tmp.name) / 'p'

    def tearDown(self):
        self.tmp.cleanup()

    def test_reads_only_what_is_new_and_values_it(self):
        t = lambda m: f'2026-12-02T11:{m:02d}:00.000Z'
        feed = Feed({'case1': [tx(3, 'open', 'boots1', t(3)), tx(2, 'open', 'knife', t(2), skills={'attack': 9})],
                     'dismantleItem': [tx(5, 'dismantleItem', 'boots1', t(4), scraps=6)],
                     'craftItem': [tx(6, 'craftItem', 'sniper', t(5), pid='bob', scraps=162, skills={'attack': 120})]})
        gear = {'boots1': {'level': 1.5, 'rolls': {'armor=5': {'price': 1.6}}}, 'knife': {'level': 2.0, 'rolls': {}},
                'sniper': {'level': 30.0, 'rolls': {}}}
        pay = {'commodities': {'case1': {'price': 3.0, 'trades': [
                                   {'sold_at': '2026-12-02T10:00:00Z', 'unit_price': 2.5, 'quantity': 2, 'seller_id': 'mkt', 'buyer_id': 'ann'},
                                   {'sold_at': '2026-12-02T11:05:00Z', 'unit_price': 2.8, 'quantity': 1, 'seller_id': 'mkt', 'buyer_id': 'zed'}]},
                               'scraps': {'price': 0.25}, 'steel': {'price': 2.0}, 'case2': {'price': 9.0}}}
        cases.collect(feed, self.arch, NOW, payload=pay)
        # a second run with one newer opening reads just that one
        feed.streams['case1'].insert(0, tx(9, 'open', 'helmet1', t(9)))
        state, read = cases.collect(feed, self.arch, NOW, payload=pay)
        self.assertEqual(read['case1'], 1)
        self.assertEqual(read['dis'], 0)
        body = cases.build(self.arch, pay, gear, NOW)['windows']['7']
        p = body['payouts']['case1']
        self.assertEqual(p['opened'], 3)
        self.assertEqual(body['dismantled'], {'boots1': [1, 6]})
        rows = {r[0]: dict(zip(body['player_columns'], r)) for r in body['players']}
        self.assertEqual(rows['ann']['case1'], 3)
        # opened at 11:02 and 11:03 (last fill 2.5 at 10:00... then 2.8 at 11:05) and 11:09 (2.8)
        self.assertAlmostEqual(rows['ann']['cases_cost'], 2.5 + 2.5 + 2.8)
        self.assertEqual(rows['ann']['cases_bought'], 2)
        self.assertAlmostEqual(rows['ann']['cases_paid'], 5.0)
        self.assertAlmostEqual(p['cost_at_opening'], (2.5 + 2.5 + 2.8) / 3, places=4)
        self.assertEqual(rows['ann']['scraps_from_dismantles'], 6)
        self.assertEqual(rows['bob']['crafted'], 1)
        self.assertEqual(rows['bob']['steel_into_crafts'], 8)          # tier 4: 2^3
        self.assertAlmostEqual(rows['bob']['craft_materials'], 162 * 0.25 + 8 * 2.0)
        self.assertAlmostEqual(rows['bob']['craft_result'], 30.0 - (162 * 0.25 + 8 * 2.0))


if __name__ == '__main__':
    unittest.main()
