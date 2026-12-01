import unittest
from datetime import datetime, timezone

import daily
import traders

NOW = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)


class Daily(unittest.TestCase):
    def test_trading_profit_lands_on_the_day_of_the_sale(self):
        d1 = datetime(2026, 11, 30, 10, tzinfo=timezone.utc).timestamp()
        d2 = datetime(2026, 12, 1, 10, tzinfo=timezone.utc).timestamp()
        got = {}
        traders.score([(d1, 'iron', 1.0, 10, 'mkt', 'ann'), (d2, 'iron', 1.5, 10, 'ann', 'mkt')], got)
        self.assertEqual(got['ann'], {'2026-12-01': 5.0})

    def test_summed_by_country_with_counts(self):
        pay = {'users': {'ann': {'country': 'uk'}, 'bob': {'country': 'uk'}, 'cat': {'country': 'fr'}}}
        body = daily.build(pay, NOW, {'ann': {'2026-12-01': 5.0}, 'bob': {'2026-12-01': -2.0}, 'zed': {'2026-12-02': 1.0}},
                           {'cat': {'2026-12-02': 7.4}, 'ann': {'2025-01-01': 99.0}})
        i = body['days'].index('2026-12-01')
        self.assertEqual(len(body['days']), 30)
        self.assertEqual(body['countries']['uk'][i], [3, 0, 2, 0])
        self.assertEqual(body['countries']['fr'][-1], [0, 7, 0, 1])
        self.assertEqual(body['countries']['none'][-1], [1, 0, 1, 0])   # out-of-window day dropped


if __name__ == '__main__':
    unittest.main()
