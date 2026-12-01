import unittest
from datetime import datetime, timedelta, timezone

import crafters

NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
T = (NOW - timedelta(days=1)).isoformat().replace('+00:00', 'Z')


def trade(good_price, q, seller, buyer, **kw):
    return dict({'sold_at': T, 'unit_price': good_price, 'quantity': q, 'seller_id': seller, 'buyer_id': buyer}, **kw)


def sale(seller, price):
    return {'sold_at': T, 'seller_id': seller, 'money': price, 'quantity': 1}


class Crafters(unittest.TestCase):
    def payload(self, boots, others):
        return {'commodities': {
                    'steel': {'trades': [trade(2.0, 1000, 'mkt', 'ann'), trade(2.0, 1000, 'mkt', 'bob'),
                                         trade(2.0, 50, 'mkt', 'gov', buyer_for='c:uk')]},
                    'scraps': {'trades': [trade(0.25, 100000, 'mkt', 'ann')]}},
                'categories': {
                    'boots5': {'tier': 'legendary', 'slot': 'boots', 'transactions': [sale('ann', 200.0)] * boots + [sale('bob', 160.0)] * 7},
                    'helmet5': {'tier': 'legendary', 'slot': 'helmet', 'transactions': [sale('ann', 120.0)] * others + [sale('bob', 160.0)] * 7}}}

    def test_tier_comes_from_the_item_code_not_the_named_tier(self):
        b = crafters.build(self.payload(boots=30, others=2), NOW)   # the game sends tier 'legendary', not 5
        r = {r[0]: dict(zip(b['columns'], r)) for r in b['crafters']}['ann']
        self.assertEqual([t[0] for t in r['tiers']], [5])

    def test_aimed_craft_costs_twice_the_steel_and_random_does_not(self):
        b = crafters.build(self.payload(boots=30, others=2), NOW)
        out = {r[0]: dict(zip(b['columns'], r)) for r in b['crafters']}
        ann = out['ann']
        self.assertEqual(ann['tiers'], [[5, 32, 'boots']])                # 30 of 32 tier-5 pieces were boots
        # boots aimed: 486 scrap @0.25 + 32 steel @2.0; the helmets random: 486 @0.25 + 16 @2.0
        self.assertEqual(ann['materials'], round(30 * (486 * 0.25 + 32 * 2) + 2 * (486 * 0.25 + 16 * 2)))
        self.assertEqual(ann['revenue'], 30 * 200 + 2 * 120)
        self.assertFalse(ann['own_scrap'])
        bob = out['bob']
        self.assertIsNone(bob['tiers'][0][2])                             # an even split is random
        self.assertTrue(bob['own_scrap'])                                # bought no scrap: valued at market
        self.assertNotIn('gov', out)                                     # steel bought for a country, no gear

    def test_low_tiers_are_case_drops_not_crafts(self):
        pay = self.payload(boots=30, others=2)
        pay['categories']['knife'] = {'tier': 1, 'slot': 'weapon', 'transactions': [sale('ann', 1.5)] * 50}
        b = crafters.build(pay, NOW)
        ann = {r[0]: dict(zip(b['columns'], r)) for r in b['crafters']}['ann']
        self.assertEqual(ann['pieces'], 32)                               # the 50 knives are not counted
        self.assertEqual([t[0] for t in ann['tiers']], [5])

    def test_steel_not_yet_in_sold_gear(self):
        b = crafters.build(self.payload(boots=1, others=0), NOW)
        ann = {r[0]: dict(zip(b['columns'], r)) for r in b['crafters']}['ann']
        self.assertEqual(ann['steel_left'], 1000 - 16)                    # one random boot used 16


if __name__ == '__main__':
    unittest.main()


class CraftersOverTime(unittest.TestCase):
    """Materials are costed oldest first: bought cheap early and crafted late is cheap."""

    def test_oldest_purchase_is_used_first(self):
        day = lambda d: (NOW - timedelta(days=d)).isoformat().replace('+00:00', 'Z')
        pay = {'commodities': {
                   'steel': {'trades': [dict(sold_at=day(5), unit_price=1.0, quantity=16, seller_id='m', buyer_id='ann'),
                                        dict(sold_at=day(1), unit_price=3.0, quantity=16, seller_id='m', buyer_id='ann')]},
                   'scraps': {'trades': [dict(sold_at=day(5), unit_price=0.25, quantity=486, seller_id='m', buyer_id='ann')]}},
               'categories': {'boots5': {'tier': 'legendary', 'slot': 'boots', 'transactions': [dict(sold_at=day(1), seller_id='ann', money=200.0, quantity=1)]}}}
        b = crafters.build(pay, NOW)
        ann = {r[0]: dict(zip(b['columns'], r)) for r in b['crafters']}['ann']
        self.assertEqual(ann['materials'], round(486 * 0.25 + 16 * 1.0))     # the cheap steel, not the dear or the average
        self.assertEqual(ann['steel_left'], 16)                              # the dear steel is still there

    def test_thirty_days_from_archived_days(self):
        import gzip, json, tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            arch = Path(tmp)
            (arch / 'trades').mkdir()
            for d, price in (('2026-11-20', 1.0), ('2026-11-25', 2.0)):
                rec = {'date': d, 'items': ['steel', 'scraps'], 'users': ['ann', 'm'],
                       'columns': ['item', 'unit_price', 'second_of_day', 'quantity', 'seconds_on_market', 'seller', 'buyer', 'id', 'seller_for', 'buyer_for'],
                       'sales': [[0, price, 10, 16, 0, 1, 0, 'a' + d, None, None], [1, 0.25, 11, 486, 0, 1, 0, 'b' + d, None, None]]}
                with gzip.open(arch / 'trades' / f'{d}.json.gz', 'wt') as h:
                    json.dump(rec, h)
                (arch / f'{d}.json').write_text(json.dumps({'sales': [{'item_code': 'boots5', 'seller_id': 'ann', 'money': 200.0, 'quantity': 1}]}))
            self.assertEqual(crafters.write_crafting_days(arch, NOW), 2)
            body = crafters.build_long(arch, {'commodities': {}, 'categories': {}}, NOW)
            ann = {r[0]: dict(zip(body['columns'], r)) for r in body['crafters']}['ann']
            self.assertEqual(ann['pieces'], 2)
            self.assertEqual(ann['materials'], round(2 * 486 * 0.25 + 16 * 1.0 + 16 * 2.0))
            self.assertEqual(body['window_days'], 30)
