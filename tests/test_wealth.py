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
        wealth.write_wealth(game(calls), self.pub, self.arch, NOW + timedelta(hours=1), per_run=10)
        self.assertEqual(calls, ['refuses'])                                 # fresh ones are not asked again
        calls.clear()
        wealth.write_wealth(game(calls), self.pub, self.arch, NOW + timedelta(hours=7), per_run=2)
        self.assertEqual(len(calls), 2)                                      # stale again, but a few per run


if __name__ == '__main__':
    unittest.main()
