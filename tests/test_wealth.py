import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import wealth

NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


def game(calls):
    def call(proc, params):
        calls.append(params['userId'])
        if params['userId'] == 'refuses':
            raise RuntimeError('403')
        return {'stats': {'wealth': {'money': 100.0, 'companies': 50.0, 'items': 5, 'equipments': 1, 'weapons': 2, 'total': 158.0}}}
    return call


class Wealth(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pub, self.arch = Path(self.tmp.name, 'pub'), Path(self.tmp.name, 'arch')
        self.pub.mkdir()
        (self.pub / 'traders.json').write_text(json.dumps({'top': [{'id': 'a'}, {'id': 'b'}, {'id': 'refuses'}]}))
        (self.pub / 'crafters30.json').write_text(json.dumps({'crafters': [['c', 0, 0, 0, 0, 0, 0, [], 0, 0, 500, 0], ['a', 0, 0, 0, 0, 0, 0, [], 0, 0, 9, 0]]}))

    def tearDown(self):
        self.tmp.cleanup()

    def test_keeps_the_watched_players_and_refreshes_only_stale_ones(self):
        calls = []
        wealth.write_wealth(game(calls), self.pub, self.arch, NOW, per_run=10)
        feed = json.loads((self.pub / 'wealth.json').read_text())
        self.assertEqual(sorted(feed['players']), ['a', 'b', 'c'])          # the refusal is skipped, not fatal
        self.assertEqual(feed['players']['a']['money'], 100.0)
        self.assertEqual(sorted(calls), ['a', 'b', 'c', 'refuses'])          # a appears once though on both lists
        calls.clear()
        wealth.write_wealth(game(calls), self.pub, self.arch, NOW + timedelta(minutes=5), per_run=10)
        self.assertEqual(calls, ['refuses'])                                 # a rerun minutes later asks nothing new
        calls.clear()
        wealth.write_wealth(game(calls), self.pub, self.arch, NOW + timedelta(minutes=15), per_run=10)
        self.assertEqual(sorted(calls), ['a', 'b', 'c', 'refuses'])          # the next run reads them all again
        calls.clear()
        wealth.write_wealth(game(calls), self.pub, self.arch, NOW + timedelta(minutes=30), per_run=2)
        self.assertEqual(len(calls), 2)                                      # never past the ceiling

    def test_the_top_50_of_each_board_from_profit_by_day(self):
        day = lambda d: (NOW - timedelta(days=d)).date().isoformat()
        # 60 traders who did well this week; 'old' did best of all, but 20 days ago
        trade = {'t%02d' % i: {day(1): 1000 - i} for i in range(60)}
        trade['old'] = {day(20): 10 ** 6}
        craft = {'crafter': {day(2): 5000}}                      # only on the trading + crafting boards
        ids = wealth.watch_list(self.pub, NOW, trade, craft)
        self.assertIn('t00', ids)
        self.assertIn('t48', ids)
        self.assertNotIn('t59', ids)                              # 7-day trading top 50 is t00..t49, and the
        self.assertIn('old', ids)                                 # 30-day boards add 'old'; t49 drops off those
        self.assertIn('crafter', ids)
        self.assertEqual(len(ids), len(set(ids)))

    def test_players_who_leave_the_top_are_dropped(self):
        day = (NOW - timedelta(days=1)).date().isoformat()
        calls = []
        wealth.write_wealth(game(calls), self.pub, self.arch, NOW, trade_daily={'x': {day: 5}, 'y': {day: 4}})
        wealth.write_wealth(game(calls), self.pub, self.arch, NOW + timedelta(minutes=15), trade_daily={'x': {day: 5}})
        feed = json.loads((self.pub / 'wealth.json').read_text())
        self.assertEqual(sorted(feed['players']), ['x'])


if __name__ == '__main__':
    unittest.main()
