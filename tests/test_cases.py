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

    def test_openings_kept_by_the_hour(self):
        day = cases._new_day()
        for i, at in enumerate(['2026-12-02T09:10:00.000Z', '2026-12-02T09:55:00.000Z', '2026-12-02T14:00:00.000Z']):
            cases.fold(day, 'case1', tx(i, 'open', 'boots1', at))
        cases.fold(day, 'case2', tx(9, 'open', 'knife', '2026-12-02T23:59:00.000Z', case='case2'))
        p = day['players']['ann']
        self.assertEqual(p['o'], {'case1': 3, 'case2': 1})
        self.assertEqual(p['oh'], {'case1': {'09': 2, '14': 1}, 'case2': {'23': 1}})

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
        # tier 4: 2^3 steel random, twice that aimed; one craft cannot tell which
        self.assertEqual((rows['bob']['steel_low'], rows['bob']['steel_high'], rows['bob']['steel_into_crafts']), (8, 16, 12))
        self.assertAlmostEqual(rows['bob']['craft_materials'], 162 * 0.25 + 12 * 2.0)
        self.assertAlmostEqual(rows['bob']['craft_result'], 30.0 - (162 * 0.25 + 12 * 2.0))


    def test_dismantles_cost_what_was_paid_for_that_piece_else_market_value(self):
        """A dismantled piece bought on the market (same item, same rolls) is costed at what was paid
        (an earlier boiled-down day and today's cache both count); one not bought - here their own
        craft - at its market value for its rolls."""
        import gzip
        import crafters
        t = lambda m: f'2026-12-02T11:{m:02d}:00.000Z'
        lo, hi = {'armor': 50}, {'armor': 58}
        feed = Feed({'dismantleItem': [tx(1, 'dismantleItem', 'helmet5', t(1), pid='vel', scraps=150, skills=lo),
                                       tx(2, 'dismantleItem', 'helmet5', t(2), pid='vel', scraps=150, skills=lo),
                                       tx(3, 'dismantleItem', 'helmet5', t(3), pid='vel', scraps=150, skills=hi),
                                       tx(4, 'dismantleItem', 'tank', t(4), pid='vel', scraps=300, skills={'attack': 300}),
                                       tx(5, 'dismantleItem', 'odd9', t(5), pid='vel', scraps=10)],
                     'craftItem': [tx(6, 'craftItem', 'tank', t(0), pid='vel', scraps=486, skills={'attack': 300})]})
        cases.collect(feed, self.arch, NOW, payload={})
        # yesterday, boiled down: vel bought a low-roll helmet5 for 30, and a high one to wear
        (self.arch / 'crafting').mkdir(parents=True)
        with gzip.open(self.arch / 'crafting' / '2026-12-01.json.gz', 'wt') as h:
            json.dump({'market': {}, 'players': {}, 'gb': {'vel': {'helmet5': {'armor=50': [1, 30.0], 'armor=60': [1, 200.0]}}}}, h)
        # today, in the cache: another low-roll helmet5 for 40, and someone else's buy
        pay = {'categories': {'helmet5': {'transactions': [
                   {'sold_at': '2026-12-02T09:00:00Z', 'buyer_id': 'vel', 'seller_id': 'x', 'money': 40.0, 'quantity': 1, 'skills': lo},
                   {'sold_at': '2026-12-02T09:30:00Z', 'buyer_id': 'zed', 'seller_id': 'x', 'money': 99.0, 'quantity': 1, 'skills': hi}]}},
               'commodities': {'scraps': {'price': 0.2}, 'steel': {'price': 2.0}}}
        gear = {'helmet5': {'level': 50.0, 'rolls': {'armor=58': {'price': 60.0}}}, 'tank': {'level': 70.0, 'rolls': {}}}
        self.assertEqual(crafters.gear_bought(self.arch, pay, '2026-11-26', NOW),
                         {'vel': {'helmet5': {'armor=50': [2, 70.0], 'armor=60': [1, 200.0]}}, 'zed': {'helmet5': {'armor=58': [1, 99.0]}}})
        body = cases.build(self.arch, pay, gear, NOW)['windows']['7']
        v = {r[0]: dict(zip(body['player_columns'], r)) for r in body['players']}['vel']
        self.assertEqual(v['dismantled'], 5)
        self.assertEqual(v['dismantle_costed'], 4)          # odd9 has no price: left out
        self.assertEqual(v['dismantle_bought'], 2)          # the two low-roll helmets: bought, at 35 each
        self.assertAlmostEqual(v['dismantle_paid'], 70.0)  # not the 200 one they bought to wear
        self.assertEqual(v['dismantle_own_crafts'], 1)      # the tank was theirs
        self.assertAlmostEqual(v['dismantle_cost'], 70.0 + 60.0 + 70.0)  # + the armor=58 helmet and the tank at market
        self.assertAlmostEqual(v['dismantle_scrap_value'], 750 * 0.2)  # odd9's 10 scraps not counted either
        self.assertAlmostEqual(v['dismantle_result'], 750 * 0.2 - 200.0)

    def test_dismantles_from_before_rolls_were_kept_are_not_costed(self):
        """An archive day written before per-player rolls: counted as dismantled, not costed."""
        import gzip
        store = self.arch / 'cases'; store.mkdir(parents=True)
        with gzip.open(store / '2026-12-01.json.gz', 'wt') as h:
            json.dump({'open': {}, 'dis': {'tank': [2, 600.0]}, 'craft': {}, 'craftr': {},
                       'players': {'old': {'d': {'tank': 2}, 'ds': 600.0}}}, h)
        body = cases.build(self.arch, {'commodities': {'scraps': {'price': 0.2}}}, {'tank': {'level': 70.0}}, NOW)['windows']['7']
        v = {r[0]: dict(zip(body['player_columns'], r)) for r in body['players']}['old']
        self.assertEqual((v['dismantled'], v['dismantle_costed'], v['dismantle_cost'], v['dismantle_result']), (2, 0, 0.0, 0))

    def test_steel_from_the_mix_of_slots(self):
        # a random crafter (Vel's real tier 4 and 5 mix): about all random
        vel = {'boots4': 46, 'chest4': 46, 'gloves4': 61, 'helmet4': 39, 'pants4': 55, 'sniper': 103,
               'boots5': 15, 'chest5': 18, 'gloves5': 23, 'helmet5': 19, 'pants5': 19, 'tank': 35}
        est, lo, hi, aimed = cases.steel_used(vel)
        self.assertEqual((lo, hi), (est, est))
        self.assertLess(abs(est - (350 * 8 + 129 * 16)) / est, 0.05)
        self.assertLess(aimed, 0.05 * 479)
        # all aimed at boots: twice the steel
        self.assertEqual(cases.steel_used({'boots5': 40}), (40 * 32, 40 * 32, 40 * 32, 40))
        # 100 random (30 tanks, 14 of each armour) plus 30 aimed at boots
        self.assertEqual(cases.steel_used({'boots5': 44, 'chest5': 14, 'pants5': 14, 'gloves5': 14, 'helmet5': 14, 'tank': 30}),
                         (100 * 16 + 30 * 32,) * 3 + (30,))
        # too few to tell: a range
        self.assertEqual(cases.steel_used({'boots5': 3}), (72, 48, 96, 0))
        # read day by day: a burst of aimed boots between random days (the admin's real 2-5 Dec);
        # pooled, the week blurs it (11 aimed); per day it is the 12 it was
        days = [{'boots6': 5, 'chest6': 5, 'gloves6': 2, 'helmet6': 2, 'jet': 3, 'pants6': 4}, {'boots5': 12},
                {'boots5': 4, 'chest5': 2, 'gloves5': 4, 'helmet5': 3, 'pants5': 7, 'tank': 4}]
        self.assertEqual(cases.steel_used(days), (21 * 32 + 24 * 16 + 12 * 32,) * 3 + (12,))
        # days too small to read alone are read together
        self.assertEqual(cases.steel_used([{'boots5': 3}, {'boots5': 3}]), (6 * 32,) * 3 + (6,))

    def test_day_totals_keep_gear_buyers_by_rolls(self):
        import crafters
        agg = crafters._new()
        crafters.add_gear_buy(agg, 'ann', 'boots5', {'dodge': 30}, 12.0)
        crafters.add_gear_buy(agg, 'ann', 'boots5', {'dodge': 30}, 14.0)
        crafters.add_gear_buy(agg, 'ann', 'boots5', {'dodge': 31}, 20.0)
        crafters.add_gear_buy(agg, 'ann', 'scraps', None, 1.0)         # not gear
        crafters.add_gear_buy(agg, None, 'boots5', {'dodge': 30}, 1.0)
        self.assertEqual(agg['gb'], {'ann': {'boots5': {'dodge=30': [2, 26.0], 'dodge=31': [1, 20.0]}}})

if __name__ == '__main__':
    unittest.main()


class Loot(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.arch = Path(self.tmp.name) / 'a'

    def tearDown(self):
        self.tmp.cleanup()

    def test_battle_loot_is_kept_per_player_and_valued(self):
        at = '2026-12-02T11:04:00.000Z'
        drop = {'_id': 'l1', 'createdAt': at, 'buyerId': 'ann', 'transactionType': 'battleLoot',
                'item': {'code': 'boots5', 'skills': {'dodge': 33}}}
        cases_ = {'_id': 'l2', 'createdAt': at, 'buyerId': 'ann', 'transactionType': 'battleLoot', 'itemCode': 'case1', 'quantity': 2}
        knife = {'_id': 'l3', 'createdAt': at, 'buyerId': 'bob', 'transactionType': 'battleLoot', 'item': {'code': 'knife', 'skills': {'attack': 9}}}
        state, read = cases.collect(Feed({'battleLoot': [drop, cases_, knife]}), self.arch, NOW, payload={})
        self.assertEqual(read['loot'], 3)
        day = cases._load_day(self.arch / 'cases', '2026-12-02')
        self.assertEqual(day['loot'], {'boots5': {'dodge=33': 1}, 'case1': {'': 2}, 'knife': {'attack=9': 1}})
        self.assertEqual(day['players']['ann']['lc'], {'boots5': 1, 'case1': 2})
        self.assertEqual(day['players']['ann']['lh'], {'11': {'boots5': {'dodge=33': [1, 0.0]}}})
        self.assertNotIn('lh', day['players']['bob'])               # tier 1: not held
        gear = {'boots5': {'level': 170.0, 'rolls': {'dodge=33': {'price': 180.0}}}, 'knife': {'level': 1.0, 'rolls': {}}}
        body = cases.build(self.arch, {'commodities': {'case1': {'price': 3.0}}}, gear, NOW)['windows']['7']
        rows = {r[0]: dict(zip(body['player_columns'], r)) for r in body['players']}
        self.assertEqual((rows['ann']['loot_items'], rows['ann']['loot_value']), (3, 186.0))
        self.assertEqual(body['loot']['case1'], [2, 3.0])


class Backfill(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.arch = Path(self.tmp.name) / 'a'

    def tearDown(self):
        self.tmp.cleanup()

    def test_heavy_openers_get_their_case_rolls_back_once(self):
        store = self.arch / 'cases'; store.mkdir(parents=True)
        day = cases._new_day()
        day['players']['ann'] = {'o': {'case1': 150}}
        day['players']['zed'] = {'o': {'case1': 3}, 'kh': {'11': {}}}          # keeping began at 11:00
        cases._save_day(store, '2026-12-02', day)
        mine = [tx(i, 'open', 'boots5' if i % 2 else 'boots1', f'2026-12-02T{h:02d}:0{i}:00.000Z', skills={'dodge': 30 + i})
                for i, h in ((1, 11), (3, 9), (5, 8), (2, 8))]
        calls = []

        def game(proc, q):
            calls.append(q)
            if q.get('userId') == 'ann':
                start = int(q.get('cursor') or 0)
                return {'items': mine[start:start + 2], 'nextCursor': str(start + 2) if start + 2 < len(mine) else None}
            return {'items': [], 'nextCursor': None}
        pay = {'commodities': {'case1': {'price': 3.0, 'trades': []}}}
        state, _ = cases.collect(game, self.arch, NOW, payload=pay)
        self.assertEqual(state['backfill']['filter'], 'userId')
        self.assertEqual(state['backfill']['pieces'], 2)          # 09:03 and 08:05; 11:01 is already kept, 08:02 tier 1
        kh = cases._load_day(store, '2026-12-02')['players']['ann']['kh']
        self.assertEqual(kh, {'09': {'boots5': {'dodge=33': [1, 3.0]}}, '08': {'boots5': {'dodge=35': [1, 3.0]}}})
        n = len(calls)
        cases.collect(game, self.arch, NOW, payload=pay)
        self.assertFalse([q for q in calls[n:] if q.get('userId')])  # never again


class FillGaps(unittest.TestCase):
    """A run that runs out of time reads on later from where it stopped, counting nothing twice."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.arch = Path(self.tmp.name) / 'a'

    def tearDown(self):
        self.tmp.cleanup()

    def dis(self, i, m):
        return tx(i, 'dismantleItem', 'boots5', f'2026-12-02T11:{m:02d}:00.000Z', pid=f'p{i}', scraps=6)

    def test_a_short_run_is_read_on_later_and_nothing_counts_twice(self):
        feed = Feed({'dismantleItem': [self.dis(1, 1)]})
        cases.collect(feed, self.arch, NOW)                      # cold start: marker at 11:01
        new = [self.dis(i, i) for i in range(30, 1, -1)]          # 29 rows, 11:30 down to 11:02
        feed.streams['dismantleItem'] = new + feed.streams['dismantleItem']
        old = cases.PAGES.get('dis')
        cases.PAGES['dis'] = 3                                    # 6 rows a run
        try:
            state, read = cases.collect(feed, self.arch, NOW)
            self.assertEqual(read['dis'], 6)
            self.assertEqual(len(state['open']), 1)
            self.assertEqual(read['filled']['dis'], 6)           # this run reads on with what is left
            # newer rows arrive, pushing the game's offset cursor back: nothing is read twice
            feed.streams['dismantleItem'] = [self.dis(i, i) for i in range(40, 35, -1)] + feed.streams['dismantleItem']
            for _ in range(4):
                state, read = cases.collect(feed, self.arch, NOW)
        finally:
            cases.PAGES['dis'] = old
        self.assertEqual(state['open'], [])
        self.assertEqual(state['gaps'], [])
        with __import__('gzip').open(self.arch / 'cases' / '2026-12-02.json.gz', 'rt') as f:
            day = json.load(f)
        self.assertEqual(day['dis']['boots5'][0], 1 + 29 + 5)
        self.assertEqual(sorted(day['players']), sorted(f'p{i}' for i in [1] + list(range(2, 31)) + list(range(36, 41))))
        self.assertTrue(all(sum(p['d'].values()) == 1 for p in day['players'].values()))

    def test_a_stretch_left_unread_for_hours_becomes_a_gap(self):
        st = {'streams': {}, 'gaps': [], 'open': [{'stream': 'dis', 'stop': {'at': '2026-12-02T03:00:00.000Z', 'ids': []},
                                                    'from': {'at': '2026-12-02T03:10:00.000Z', 'ids': []}, 'cursor': '4',
                                                    'opened': '2026-12-02T04:00:00+00:00'}]}
        got = cases.fill_gaps(lambda *a: {'items': []}, st, 0, lambda n, r: None, NOW)   # out of time
        self.assertEqual(st['open'], [])
        self.assertEqual(st['gaps'], [['dis', '2026-12-02T03:00:00.000Z', '2026-12-02T03:10:00.000Z']])


class LogGaps(unittest.TestCase):
    def test_only_recent_gaps_go_out(self):
        from datetime import datetime, timezone
        now = datetime(2026, 12, 8, 18, tzinfo=timezone.utc)
        st = {"since": "2026-11-30T00:00:00+00:00", "checked_at": now.isoformat(),
              "gaps": [["dis", "2026-10-01T00:00:00.000Z", "2026-10-01T01:00:00.000Z"],
                       ["case1", "2026-12-07T10:00:00.000Z", "2026-12-07T10:20:00.000Z"]]}
        out = cases.log_gaps(st, now)
        self.assertEqual(out["gaps"], [["case1", "2026-12-07T10:00:00.000Z", "2026-12-07T10:20:00.000Z"]])
        self.assertEqual(out["columns"], ["stream", "from", "to"])


class SupplyReads(unittest.TestCase):
    def test_small_streams_are_read_before_the_big_ones(self):
        names = [n for n, _ in cases.STREAMS]
        self.assertLess(max(names.index(n) for n in ("case2", "craft", "loot")), min(names.index(n) for n in ("case1", "dis")))
        self.assertGreaterEqual(cases.PAGES["case1"], 150)
        self.assertGreaterEqual(cases.PAGES["dis"], 150)
        self.assertEqual(set(cases.PARALLEL), {"case1", "dis"})

    def test_craft_shape_counts_fields_and_amounts_by_tier(self):
        rows = [{"_id": "a", "createdAt": "x", "buyerId": "p", "transactionType": "craftItem", "itemCode": "steel", "quantity": 8, "item": {"code": "helmet4"}},
                {"_id": "b", "createdAt": "x", "buyerId": "p", "transactionType": "craftItem", "itemCode": "steel", "quantity": 16, "item": {"code": "helmet4"}},
                {"_id": "c", "createdAt": "x", "buyerId": "p", "transactionType": "craftItem", "item": {"code": "hammer2"}}]
        got = cases.craft_shape(rows)
        self.assertEqual(got["fields"], {"transactionType": 3, "itemCode": 2, "quantity": 2, "item": 3})
        self.assertEqual(got["by_tier"][4], {("steel", 8, None): 1, ("steel", 16, None): 1})
        self.assertEqual(got["by_tier"][2], {(None, None, None): 1})
