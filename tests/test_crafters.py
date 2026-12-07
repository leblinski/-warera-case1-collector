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
            self.assertEqual(ann['tiers'], [[5, 30, 'boots']])
            self.assertEqual(ann['materials'], round(486 * 0.25 + 32 * 2.0))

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


class CraftersOverTime(unittest.TestCase):
    """The 30-day table, from gear sold."""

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
            self.assertEqual(body['window_days'], 30)




if __name__ == '__main__':
    unittest.main()
