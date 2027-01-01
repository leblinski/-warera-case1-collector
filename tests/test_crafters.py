import gzip
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import cases
import crafters
import pnl

NOW = datetime(2026, 12, 8, 12, 30, tzinfo=timezone.utc)
COST = 486 * 0.25 + 16 * 2.0          # a random tier-5 piece from 486 scrap @0.25 and 16 steel @2.0


def at(hours_ago, now=NOW):
    return (now - timedelta(hours=hours_ago)).isoformat().replace('+00:00', 'Z')


def buy(good, q, p, hours_ago, who='ann'):
    return dict(sold_at=at(hours_ago), unit_price=p, quantity=q, seller_id='m', buyer_id=who)


def sale(code, rolls, money, hours_ago, who='ann'):
    return dict(sold_at=at(hours_ago), seller_id=who, buyer_id='x', money=money, quantity=1, item_code=code, skills=rolls)


class World:
    """An archive with the game's craft log (cases day files, written by cases.fold) and a payload."""

    def __init__(self, d):
        self.arch, self.days = Path(d), {}
        self.steel, self.scraps, self.gear = [], [], []

    def craft(self, code, rolls, hours_ago, who='ann', n=1, kind='craft', scraps=0):
        t = NOW - timedelta(hours=hours_ago)
        body = self.days.setdefault(t.date().isoformat(), cases._new_day())
        for _ in range(n):
            raw = {'createdAt': at(hours_ago), 'buyerId': who, 'item': {'code': code, 'skills': rolls}}
            if scraps:
                raw.update(itemCode='scraps', quantity=scraps)
            cases.fold(body, 'dis' if kind == 'dis' else 'craft', raw)

    def case(self, code, rolls, hours_ago, who, price):
        t = NOW - timedelta(hours=hours_ago)
        body = self.days.setdefault(t.date().isoformat(), cases._new_day())
        cases.fold(body, 'case1', {'createdAt': at(hours_ago), 'buyerId': who, 'item': {'code': code, 'skills': rolls}}, price=price)

    def payload(self):
        cats = {}
        for t in self.gear:
            cats.setdefault(t['item_code'], {'transactions': []})['transactions'].append(t)
        return {'commodities': {'steel': {'trades': self.steel}, 'scraps': {'trades': self.scraps}}, 'categories': cats}

    def run(self, now=NOW, values=None, keep=True):
        store = self.arch / 'cases'; store.mkdir(exist_ok=True)
        for day, body in self.days.items():
            cases._save_day(store, day, body)
        hours, held = {}, {}
        body = crafters.build(self.payload(), now, self.arch, hours, self.arch / 'ledger.json' if keep else None, values or {}, held)
        rows = {r[0]: dict(zip(body['columns'], r)) for r in body['crafters']}
        return rows, hours, held


class CraftTime(unittest.TestCase):
    def test_a_piece_is_costed_when_crafted_and_its_sale_matched_by_rolls(self):
        with tempfile.TemporaryDirectory() as d:
            w = World(d)
            w.steel.append(buy('steel', 16, 2.0, 10)); w.scraps.append(buy('scraps', 486, 0.25, 10))
            w.craft('boots5', {'armor': 4}, 8)
            w.gear += [sale('boots5', {'armor': 4}, 200.0, 5), sale('boots5', {'armor': 9}, 300.0, 5)]   # the second: not their craft
            ann = w.run()[0]['ann']
            self.assertEqual((ann['crafted'], ann['pieces'], ann['held']), (1, 1, 0))
            self.assertEqual((ann['revenue'], ann['materials'], ann['result']), (200, round(COST), round(200 - COST)))
            # steel dearer since: the piece keeps the cost it had when crafted
            w.steel.append(buy('steel', 500, 9.0, 1, who='bob'))
            self.assertEqual(w.run(NOW + timedelta(minutes=30))[0]['ann']['result'], round(200 - COST))

    def test_unsold_pieces_are_held_at_todays_price_apart_from_the_result(self):
        with tempfile.TemporaryDirectory() as d:
            w = World(d)
            w.steel.append(buy('steel', 32, 2.0, 10)); w.scraps.append(buy('scraps', 972, 0.25, 10))
            w.craft('boots5', {'armor': 4}, 8, n=2)
            w.gear.append(sale('boots5', {'armor': 4}, 200.0, 5))
            rows, hours, held = w.run(values={'boots5': {'rolls': {'armor=4': {'price': 250.0}}}})
            ann = rows['ann']
            self.assertEqual((ann['crafted'], ann['pieces'], ann['held'], ann['held_gain']), (2, 1, 1, round(250 - COST)))
            self.assertEqual(ann['held_cost'], round(COST))
            self.assertEqual(ann['result'], round(200 - COST))
            self.assertEqual([round(x) for x in held['ann']], [round(250 - COST)] * 2 + [1, 1])
            top = pnl.build(NOW, [], [], hours, held)['players']['ann']
            self.assertEqual(top, [0, 0, round(200 - COST), round(200 - COST), round(250 - COST), round(250 - COST), 1, 1])

    def test_material_not_bought_is_valued_at_the_last_known_price(self):
        with tempfile.TemporaryDirectory() as d:
            w = World(d)
            w.steel.append(buy('steel', 100, 2.0, 40, who='bob')); w.scraps.append(buy('scraps', 1000, 0.25, 40, who='bob'))
            w.craft('boots5', {'armor': 4}, 30)                              # no trades in that hour, nothing bought
            w.gear.append(sale('boots5', {'armor': 4}, 200.0, 20))
            self.assertEqual(w.run()[0]['ann']['materials'], round(COST))

    def test_windows_go_by_craft_time(self):
        with tempfile.TemporaryDirectory() as d:
            w = World(d)
            w.steel.append(buy('steel', 1000, 2.0, 200)); w.scraps.append(buy('scraps', 100000, 0.25, 200))
            w.craft('boots5', {'armor': 1}, 9 * 24)                         # before the 7 days: counts nowhere
            w.craft('boots5', {'armor': 2}, 72)
            w.craft('boots5', {'armor': 3}, 6)
            w.gear += [sale('boots5', {'armor': 1}, 900.0, 3), sale('boots5', {'armor': 2}, 200.0, 2), sale('boots5', {'armor': 3}, 300.0, 1)]
            rows, hours, held = w.run()
            self.assertEqual((rows['ann']['crafted'], rows['ann']['pieces']), (2, 2))
            top = pnl.build(NOW, [], [], hours, held)['players']['ann']
            self.assertEqual(top[2:4], [round(300 - COST), round(500 - 2 * COST)])

    def test_a_dismantled_craft_returns_its_scrap(self):
        with tempfile.TemporaryDirectory() as d:
            w = World(d)
            w.steel.append(buy('steel', 16, 2.0, 10)); w.scraps.append(buy('scraps', 486, 0.25, 10))
            w.craft('boots5', {'armor': 4}, 8)
            w.craft('boots5', {'armor': 4}, 6, kind='dis', scraps=200)
            ann = w.run()[0]['ann']
            self.assertEqual((ann['dismantled'], ann['held'], ann['revenue'], ann['result']), (1, 0, 50, round(50 - COST)))

    def test_aimed_crafts_cost_twice_the_steel(self):
        with tempfile.TemporaryDirectory() as d:
            w = World(d)
            w.steel.append(buy('steel', 2000, 2.0, 10)); w.scraps.append(buy('scraps', 50000, 0.25, 10))
            w.craft('boots5', {'armor': 4}, 8, n=30)
            w.gear.append(sale('boots5', {'armor': 4}, 200.0, 5))
            ann = w.run()[0]['ann']
            self.assertEqual(ann['tiers'], [[5, 30, 'boots', 1.0]])
            self.assertEqual(ann['materials'], round(486 * 0.25 + 32 * 2.0))

    def test_a_craft_logged_without_rolls_matches_a_sale_of_that_item(self):
        with tempfile.TemporaryDirectory() as d:
            w = World(d)
            w.steel.append(buy('steel', 16, 2.0, 140)); w.scraps.append(buy('scraps', 486, 0.25, 140))
            w.craft('boots5', {'armor': 4}, 124)                            # 3 Dec: the log had no rolls yet
            day = w.days['2026-12-03']
            for p in day['players'].values():
                p.pop('cr', None); p.pop('ch', None)
            w.gear.append(sale('boots5', {'armor': 4}, 200.0, 5))
            ann = w.run()[0]['ann']
            self.assertEqual((ann['crafted'], ann['pieces'], ann['held'], ann['result']), (1, 1, 0, round(200 - COST)))


class AimedShare(unittest.TestCase):
    def test_a_slot_is_aimed_only_when_random_crafting_would_hardly_give_it(self):
        self.assertEqual(crafters.aim_shares({'helmet': 20}), {'helmet': 1.0})
        self.assertEqual(crafters.aim_shares({'weapon': 30, 'helmet': 14, 'chest': 14, 'boots': 14, 'gloves': 14, 'pants': 14}), {})
        self.assertEqual(crafters.aim_shares({'helmet': 2}), {})            # 2 of 2 happens 2% of the time
        self.assertEqual(crafters.aim_shares({'helmet': 3}), {'helmet': 1.0})

    def test_aiming_on_top_of_random_crafts_counts_only_the_surplus(self):
        # 100 crafts: the five other slots came out at 40/70 of their odds, so 40% were random
        got = crafters.aim_shares({'helmet': 60, 'weapon': 15, 'chest': 5, 'boots': 7, 'gloves': 6, 'pants': 7})
        self.assertEqual(list(got), ['helmet'])
        self.assertAlmostEqual(got['helmet'], (0.60 - 40 / 86 * 0.14) / 0.60, places=6)

    def test_the_ledger_carries_on_from_where_it_was(self):
        with tempfile.TemporaryDirectory() as d:
            w = World(d)
            w.steel.append(buy('steel', 16, 2.0, 10)); w.scraps.append(buy('scraps', 486, 0.25, 10))
            w.craft('boots5', {'armor': 4}, 8)
            self.assertEqual(w.run()[0]['ann']['held'], 1)
            st = json.loads((w.arch / 'ledger.json').read_text())
            self.assertEqual(st['watermark'], (NOW.replace(minute=0) - timedelta(hours=2)).isoformat())
            # an hour later it sells; the craft is not read twice
            later = NOW + timedelta(hours=1)
            w.gear.append(dict(sale('boots5', {'armor': 4}, 200.0, 0), sold_at=at(0, later)))
            ann = w.run(later)[0]['ann']
            self.assertEqual((ann['crafted'], ann['pieces'], ann['held'], ann['result']), (1, 1, 0, round(200 - COST)))

    def test_low_tiers_and_other_items_are_not_crafting(self):
        with tempfile.TemporaryDirectory() as d:
            w = World(d)
            w.craft('boots3', {'armor': 1}, 8); w.craft('flask1', {}, 8)
            self.assertEqual(w.run()[0], {})


class StillHeld(unittest.TestCase):
    """Every tier 4+ piece a player holds, wherever it came from, for the suite's "Still yours"."""

    def held(self, w, values=None):
        w.run(values=values)
        led = crafters.Ledger(json.loads((w.arch / 'ledger.json').read_text()))
        return led

    def test_pieces_from_cases_and_bought_are_held_but_not_crafting(self):
        with tempfile.TemporaryDirectory() as d:
            w = World(d)
            w.steel.append(buy('steel', 16, 2.0, 10, who='a1')); w.scraps.append(buy('scraps', 486, 0.25, 10, who='a1'))
            w.craft('boots5', {'armor': 4}, 8, who='a1')
            w.case('boots5', {'armor': 4}, 7, 'a1', 30.0)              # the same piece from a case, later
            w.case('gloves4', {'dodge': 2}, 6, 'a1', 30.0)
            w.case('boots2', {'armor': 1}, 6, 'a1', 30.0)               # tier 2: not tracked
            w.gear.append(sale('helmet6', {'hp': 7}, 900.0, 5, who='b2') | {'buyer_id': 'a1'})
            w.gear.append(sale('boots5', {'armor': 4}, 200.0, 4, who='a1'))   # takes the newest: the case one
            rows, _, held = w.run(values={'boots5': {'rolls': {'armor=4': {'price': 250.0}}}, 'gloves4': {'level': 40.0}})
            self.assertEqual((rows['a1']['crafted'], rows['a1']['pieces'], rows['a1']['revenue'], rows['a1']['held']), (1, 0, 0, 1))
            led = crafters.ledger(w.arch, w.payload(), NOW)
            got = {k: [r[1:] for r in v] for k, v in led.held['a1'].items()}
            self.assertEqual(got, {'boots5|armor=4': [[round(COST, 4)]], 'gloves4|dodge=2': [[30.0, 'k']], 'helmet6|hp=7': [[900.0, 'b']]})
            self.assertNotIn('b2', led.held)

    def test_a_sold_case_piece_leaves_crafting_alone(self):
        with tempfile.TemporaryDirectory() as d:
            w = World(d)
            w.steel.append(buy('steel', 16, 2.0, 10, who='a1')); w.scraps.append(buy('scraps', 486, 0.25, 10, who='a1'))
            w.craft('boots5', {'armor': 4}, 9, who='a1')
            w.case('boots5', {'armor': 4}, 8, 'a1', 30.0)
            w.gear.append(sale('boots5', {'armor': 4}, 200.0, 4, who='a1'))   # the case one: newer
            rows, _, held = w.run(values={'boots5': {'rolls': {'armor=4': {'price': 250.0}}}})
            self.assertEqual((rows['a1']['pieces'], rows['a1']['revenue'], rows['a1']['held']), (0, 0, 1))
            self.assertEqual(rows['a1']['held_gain'], round(250 - COST))

    def test_a_piece_gone_unseen_does_not_take_later_sales(self):
        with tempfile.TemporaryDirectory() as d:
            w = World(d)
            w.gear.append(sale('helmet5', {'criticalDamages': 93}, 120.0, 100, who='s1') | {'buyer_id': 'a1'})   # worn out since
            w.gear.append(sale('helmet5', {'criticalDamages': 93}, 121.0, 30, who='s2') | {'buyer_id': 'a1'})
            w.gear.append(sale('helmet5', {'criticalDamages': 93}, 124.0, 20, who='a1'))   # resold the new one
            led = crafters.ledger(w.arch, w.payload(), NOW)
            self.assertEqual([r[1] for r in led.held['a1']['helmet5|criticalDamages=93']], [120.0])

    def test_dismantles_logged_without_rolls_take_bought_pieces(self):
        with tempfile.TemporaryDirectory() as d:
            w = World(d)
            w.gear.append(sale('helmet5', {'criticalDamages': 96}, 122.0, 60, who='s1') | {'buyer_id': 'a1'})
            w.gear.append(sale('helmet5', {'criticalDamages': 97}, 121.0, 50, who='s2') | {'buyer_id': 'a1'})
            day = (NOW - timedelta(hours=30)).date().isoformat()
            w.days[day] = cases._new_day(); w.days[day]['players']['a1'] = {'d': {'helmet5': 1, 'boots1': 3}, 'ds': 90.0}
            w.run()
            led = crafters.ledger(w.arch, w.payload(), NOW)
            self.assertEqual(list(led.held['a1']), ['helmet5|criticalDamages=96'])     # the newer one went

    def test_battle_loot_is_held_at_no_cost(self):
        with tempfile.TemporaryDirectory() as d:
            w = World(d)
            t = NOW - timedelta(hours=5)
            body = w.days.setdefault(t.date().isoformat(), cases._new_day())
            cases.fold(body, 'loot', {'createdAt': at(5), 'buyerId': 'a1', 'transactionType': 'battleLoot',
                                      'item': {'code': 'tank', 'skills': {'attack': 200}}})
            w.run()
            led = crafters.ledger(w.arch, w.payload(), NOW)
            self.assertEqual(led.held['a1'], {'tank|attack=200': [[crafters._hk(t), 0.0, 'l']]})

    def test_shards_carry_price_and_time_to_sell(self):
        with tempfile.TemporaryDirectory() as d:
            w = World(d)
            w.case('boots5', {'armor': 4}, 9, 'a1', 30.0)
            w.case('boots5', {'armor': 4}, 3, 'a1', 32.0)
            w.case('gloves4', {'dodge': 2}, 6, 'f0', 20.0)
            for h, listed in ((30, 31), (20, 23), (10, 16)):               # 1h, 3h, 6h on the market
                w.gear.append(sale('boots5', {'armor': 4}, 200.0, h, who='zz') | {'offer_created_at': at(listed)})
            w.gear.append(sale('gloves4', {'dodge': 9}, 50.0, 2, who='zz') | {'offer_created_at': at(4)})
            values = {'boots5': {'rolls': {'armor=4': {'price': 250.0}}}, 'gloves4': {'level': 40.0}}
            w.run(values=values)
            pub = Path(d) / 'public'
            led = crafters.ledger(w.arch, w.payload(), NOW, w.arch / 'ledger.json')
            crafters.write_held(pub, led, values, w.payload(), NOW)
            self.assertEqual(sorted(p.name for p in (pub / 'held').iterdir()), sorted(f'{c}.json' for c in crafters.HELD_SHARDS))
            one = json.loads((pub / 'held' / 'a1.json').read_text())
            self.assertEqual(one['players']['a1'], [['boots5', 'armor=4', 'k', 2, crafters._hk(NOW - timedelta(hours=9)),
                                                     crafters._hk(NOW - timedelta(hours=3)), 62.0,
                                                     [[crafters._hk(NOW - timedelta(hours=9)), 30.0],
                                                      [crafters._hk(NOW - timedelta(hours=3)), 32.0]]]])
            self.assertEqual(one['px']['boots5|armor=4'], [250.0, 0, 3 * 3600])
            zero = json.loads((pub / 'held' / 'f0.json').read_text())
            self.assertEqual(zero['px']['gloves4|dodge=2'], [40.0, 1, 2 * 3600])   # by level; the item's time, too few of its own
            self.assertEqual(json.loads((pub / 'held' / '00.json').read_text())['players'], {})

    def test_a_sale_of_a_piece_never_seen_got_is_kept_for_the_stash(self):
        with tempfile.TemporaryDirectory() as d:
            w = World(d)
            w.case('boots5', {'armor': 4}, 9, 'a1', 30.0)
            w.gear.append(sale('boots5', {'armor': 4}, 200.0, 6, who='a1'))     # takes the case piece
            w.gear.append(sale('gloves5', {'dodge': 7}, 90.0, 4, who='a1'))     # got where the collector could not see
            w.run()
            pub = Path(d) / 'public'
            led = crafters.ledger(w.arch, w.payload(), NOW, w.arch / 'ledger.json')
            crafters.write_held(pub, led, {}, w.payload(), NOW)
            one = json.loads((pub / 'held' / 'a1.json').read_text())
            self.assertEqual(one['orphans'], {'a1': {'gloves5|dodge=7': [crafters._hk(NOW - timedelta(hours=4))]}})
            self.assertNotIn('a1', one['players'])


class CraftersOverTime(unittest.TestCase):
    """The 30-day table: from the craft log once it starts, from gear sold before it."""

    def test_thirty_days_from_archived_days(self):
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
            self.assertEqual(ann['before_log'], [400, ann['materials'], 400 - ann['materials'], 2])
            self.assertEqual(body['window_days'], 30)

    def test_from_the_craft_log_on_by_craft_time(self):
        with tempfile.TemporaryDirectory() as d:
            w = World(d)
            w.steel.append(buy('steel', 32, 2.0, 50)); w.scraps.append(buy('scraps', 972, 0.25, 50))
            w.craft('boots5', {'armor': 4}, 48); w.craft('boots5', {'armor': 5}, 48)
            w.gear.append(sale('boots5', {'armor': 4}, 200.0, 5))
            w.run()
            led = crafters.ledger(w.arch, w.payload(), NOW, w.arch / 'ledger.json')
            daily = {}
            body = crafters.build_long(w.arch, w.payload(), NOW, led, {}, daily=daily)
            ann = {r[0]: dict(zip(body['columns'], r)) for r in body['crafters']}['ann']
            self.assertEqual((ann['crafted'], ann['pieces'], ann['held'], ann['result'], ann['before_log']), (2, 1, 1, round(200 - COST), None))
            self.assertEqual({k: round(v) for k, v in daily['ann'].items()}, {'2026-12-06': round(200 - COST)})
            self.assertEqual(body['craft_log_from'], crafters.CRAFT_LOG_FROM)

    def test_the_daily_figure_counts_kept_and_worn_out_pieces_at_their_price(self):
        with tempfile.TemporaryDirectory() as d:
            w = World(d)
            w.steel.append(buy('steel', 48, 2.0, 50)); w.scraps.append(buy('scraps', 1458, 0.25, 50))
            for code, a in (('boots5', 4), ('gloves5', 5), ('helmet5', 6)):      # three slots: not aimed
                w.craft(code, {'armor': a}, 48)
            w.gear.append(sale('boots5', {'armor': 4}, 200.0, 5))
            w.craft('gloves5', {'armor': 5}, 6, kind='dis', scraps=162)     # worn out: a third of 486
            w.scraps.append(buy('scraps', 1, 0.25, 6))
            w.run()
            led = crafters.ledger(w.arch, w.payload(), NOW, w.arch / 'ledger.json')
            gear = {'gloves5': {'rolls': {'armor=5': {'price': 150.0}}}, 'helmet5': {'rolls': {'armor=6': {'price': 250.0}}}}
            daily = {}
            body = crafters.build_long(w.arch, w.payload(), NOW, led, gear, daily=daily)
            ann = {r[0]: dict(zip(body['columns'], r)) for r in body['crafters']}['ann']
            self.assertEqual(ann['result'], round(200 - COST + 162 * 0.25 - COST))          # the table: as before
            # the day: sold 200, worn out worth 150, held worth 250, each against its cost
            self.assertEqual(round(daily['ann']['2026-12-06']), round(200 + 150 + 250 - 3 * COST))

    def test_worn_out_pieces_are_told_from_dismantles_by_their_scrap(self):
        self.assertEqual(crafters._worn_count('boots5', 1, 162), 1)
        self.assertEqual(crafters._worn_count('boots5', 1, 486), 0)
        self.assertEqual(crafters._worn_count('boots5', 3, 162 + 2 * 486), 1)
        self.assertEqual(crafters._worn_count('boots5', 2, 100), 0)




class HeldPriceTest(unittest.TestCase):
    """A held two-stat piece is priced from its own rolls, not the item's level."""

    def test_two_stat_rolls_find_their_price(self):
        from types import SimpleNamespace
        hk = crafters._hk(NOW - timedelta(hours=5))
        led = SimpleNamespace(held={'aaaa01': {
            'jet|attack=294,criticalChance=49': [[hk, 429.05, 'c']],
            'jet|attack=249,criticalChance=44': [[hk, 429.05, 'c']],
            'jet|attack=250,criticalChance=41': [[hk, 429.05, 'c']]}}, orphan={})
        gear = {'jet': {'level': 450.5, 'rolls': {
            'attack=294;criticalChance=49': {'price': 640.0},
            'attack=249;criticalChance=44': {'price': 470.0}}}}
        px = crafters.holdings(led, gear, {}, NOW)['01']['px']
        self.assertEqual(px['jet|attack=294,criticalChance=49'][:2], [640.0, 0])
        self.assertEqual(px['jet|attack=249,criticalChance=44'][:2], [470.0, 0])
        self.assertEqual(px['jet|attack=250,criticalChance=41'][:2], [450.5, 1])   # unpriced: the level


if __name__ == '__main__':
    unittest.main()
