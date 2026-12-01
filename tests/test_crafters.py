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
                    'boots5': {'tier': 5, 'slot': 'boots', 'transactions': [sale('ann', 200.0)] * boots + [sale('bob', 160.0)] * 7},
                    'helmet5': {'tier': 5, 'slot': 'helmet', 'transactions': [sale('ann', 120.0)] * others + [sale('bob', 160.0)] * 7}}}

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
