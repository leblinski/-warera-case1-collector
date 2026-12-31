"""Synthetic transaction fixtures model the documented API; no live key needed."""
import contextlib
import copy
import io
import json
import math
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import collector as c

NOW = datetime(2026, 8, 31, 12, tzinfo=timezone.utc)
# Just past the retention window, for fixtures that must be pruned.
RETAINED_PAST = c.RETENTION_HOURS + 1
CAT = next(row for row in c.categories() if row['item_code'] == 'sniper')


def raw(txid='test-1', hours=1, price=50, code='sniper', state=100, skills=None,
        on_market=timedelta(minutes=10)):
    sold = NOW - timedelta(hours=hours)
    return {'_id': txid, 'transactionType': 'itemMarket', 'itemCode': code,
            'money': price, 'quantity': 1, 'sellerId': 'fixture-seller', 'buyerId': 'fixture-buyer',
            'createdAt': c.stamp(sold), 'offerCreatedAt': c.stamp(sold - on_market),
            'item': {'_id': 'equipment-' + txid, 'code': code, 'state': state, 'maxState': 100,
                     'skills': skills if skills is not None else {'attack': 121, 'criticalChance': 17}}}


def page(rows, cursor=None):
    return {'items': rows, 'nextCursor': cursor}


def trade(txid='trade-1', code='steel', hours=1, money=204.24, quantity=115,
          on_market=timedelta(minutes=1), kind=c.COMMODITY_TRADE_TYPE):
    """A commodity fill as the game sends it: type 'trading', with money and a quantity."""
    sold = NOW - timedelta(hours=hours)
    row = {'_id': txid, 'transactionType': kind, 'itemCode': code, 'quantity': quantity,
           'createdAt': c.stamp(sold), 'updatedAt': c.stamp(sold),
           'sellerId': 'fixture-seller', 'buyerId': 'fixture-buyer'}
    if money is not None:
        row['money'] = money
    if on_market is not None:
        row['offerCreatedAt'] = c.stamp(sold - on_market)
    return row


def collect_category(client, category, previous, now, max_pages=1000):
    code = category['item_code']
    return c.collect_market(client, [category], {code: previous}, now, max_pages)[code]


class SequenceClient:
    base_url = c.GATEWAY
    requests = 0

    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def call(self, procedure, params=None, attempts=4, timeout=None):
        self.calls.append((procedure, params))
        self.requests += 1
        result = next(self.responses)
        if isinstance(result, Exception):
            raise result
        return result


class FullClient:
    base_url = c.GATEWAY
    requests = 0

    def call(self, procedure, params=None, attempts=4, timeout=None):
        self.requests += 1
        if procedure == 'transaction.getPaginatedTransactions':
            code = (params or {}).get('itemCode')
            if code in c.COMMODITIES:
                # The per-item feed is mixed: only the trading rows are sales.
                return page([trade(code + '-new', code=code),
                             trade(code + '-craft', code=code, money=None, kind='craftItem'),
                             trade(code + '-old', code=code, hours=RETAINED_PAST)])
            return page([raw(cat['item_code'] + '-new', code=cat['item_code']) for cat in c.categories()]
                        + [raw('expired', hours=RETAINED_PAST)])
        if procedure == 'itemTrading.getPrices':
            return {code: 1.5 for code in c.COMMODITIES}
        if procedure == 'user.getUserLite':
            uid = (params or {}).get('userId')
            # The shape the probe found, trimmed: the rest is the account's own bookkeeping.
            return {'_id': uid, 'username': 'player-' + str(uid)[-4:], 'country': 'ct-1'}
        return {'buyOrders': [], 'sellOrders': []}


class CollectorTests(unittest.TestCase):
    def normalized(self, *args, **kwargs):
        return c.normalize_transaction(raw(*args, **kwargs), 'sniper')

    def test_all_categories_end_to_end_atomic_roundtrip(self):
        with contextlib.redirect_stdout(io.StringIO()):
            output = c.collect(FullClient(), now=NOW)
        self.assertEqual(output['health']['category_count'], 36)
        self.assertEqual(output['health']['transaction_count'], 36)
        self.assertEqual(output['status'], 'ok')
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / 'market.json'
            c.atomic_write(target, output)
            loaded = json.loads(target.read_text(encoding='utf-8'))
            self.assertEqual(c.validate(loaded, True, NOW), 36)
            self.assertEqual(list(Path(tmp).glob('*.tmp')), [])

    def test_exact_roll_retained_and_every_derived_field_recomputable(self):
        original = raw()
        original['item']['futureField'] = {'value': 2}
        original['sellerCountryId'] = 'fixture-country'
        tx = c.normalize_transaction(original, 'sniper')
        # Exact rolls are kept verbatim; the original payload and the wider equipment object
        # are not, because every field the collector publishes is recomputed from what is.
        self.assertEqual(tx['skills'], {'attack': 121, 'criticalChance': 17})
        self.assertEqual(tx['time_to_sell_seconds'], 600)
        self.assertTrue(tx['eligible_for_comps'])
        self.assertNotIn('raw', tx)
        self.assertNotIn('equipment', tx)
        self.assertEqual(c.derive_transaction(tx), tx)

    def test_tampered_derived_field_is_rejected_without_the_raw_payload(self):
        with contextlib.redirect_stdout(io.StringIO()):
            output = c.collect(FullClient(), now=NOW)
        loaded = json.loads(json.dumps(output))
        loaded['categories']['sniper']['transactions'][0]['unit_price'] = 999.0
        with self.assertRaises(c.CollectionError):
            c.validate(loaded)

    def test_retention_exceeds_comparison_window(self):
        # Rows older than the comparison window stay retained but stop being comparables.
        rows = [self.normalized('fresh', hours=1), self.normalized('kept', hours=c.COMPS_WINDOW_HOURS + 10)]
        self.assertGreater(c.RETENTION_HOURS, c.COMPS_WINDOW_HOURS)
        self.assertEqual(next(iter(c.aggregate(rows, NOW).values()))['fallback_48h']['count'], 1)

    def test_submillisecond_run_clock_survives_json_validation(self):
        now = NOW.replace(microsecond=123456)
        with contextlib.redirect_stdout(io.StringIO()):
            output = c.collect(FullClient(), now=now)
        loaded = json.loads(json.dumps(output))
        self.assertEqual(c.validate(loaded, True, now), 36)

    def test_platform_rounding_tolerance_still_rejects_changed_summary(self):
        with contextlib.redirect_stdout(io.StringIO()):
            output = c.collect(FullClient(), now=NOW)
        loaded = json.loads(json.dumps(output))
        roll = next(iter(loaded['categories']['pants4']['rolls'].values()))
        for window in ('primary_24h', 'fallback_48h', 'selected'):
            value = roll[window]['recency_weighted_price']
            roll[window]['recency_weighted_price'] = math.nextafter(value, math.inf)
        self.assertEqual(c.validate(loaded, True, NOW), 36)
        roll['selected']['recency_weighted_price'] += 0.01
        with self.assertRaises(c.CollectionError):
            c.validate(loaded, True, NOW)

    def test_shared_market_scan_distributes_and_filters_categories(self):
        client = SequenceClient([page([raw('knife-sale', code='knife'), raw('outside', code='other-case-equipment')], 'next'),
                                 page([raw('knife-sale', code='knife'), raw('jet-sale', code='jet'), raw('old', hours=RETAINED_PAST)])])
        result = c.collect_market(client, c.categories(), {}, NOW)
        self.assertEqual(len(client.calls), 2)
        self.assertNotIn('itemCode', client.calls[0][1])
        self.assertEqual(sum(row['transaction_count'] for row in result.values()), 2)
        # item_code is not stored per row; a record's category is its position in the output.
        self.assertEqual(result['knife']['transactions'][0]['id'], 'knife-sale')
        self.assertEqual(result['jet']['transactions'][0]['id'], 'jet-sale')
        self.assertEqual(c.unpack_transaction(result['knife']['transactions'][0], 'knife')['item_code'], 'knife')
        self.assertTrue(all(row['history_complete'] for row in result.values()))
        self.assertEqual(result['sniper']['transaction_count'], 0)

    def test_one_incomplete_category_forces_complete_market_backfill(self):
        previous = c.collect_market(SequenceClient([page([raw('known', hours=2)])]), c.categories(), {}, NOW)
        previous['jet']['history_complete'] = False
        client = SequenceClient([page([raw('known', hours=2)], 'next'), page([raw('late-jet', code='jet', hours=40)])])
        result = c.collect_market(client, c.categories(), previous, NOW)
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(result['jet']['transaction_count'], 1)
        self.assertTrue(all(row['full_scan'] for row in result.values()))

    def test_market_failure_keeps_commodity_observations(self):
        class BrokenMarket(FullClient):
            def call(self, procedure, params=None, attempts=4, timeout=None):
                if procedure == 'transaction.getPaginatedTransactions':
                    raise c.ApiError('Run time budget reached')
                return super().call(procedure, params, attempts)
        with contextlib.redirect_stdout(io.StringIO()):
            result = c.collect(BrokenMarket(), now=NOW)
        # Price and book still landed, so the rows stand. The trades share the procedure
        # that failed, so they are reported broken without condemning the row.
        self.assertTrue(all(row['status'] == 'ok' for row in result['commodities'].values()))
        self.assertTrue(all(row['trades_status'] == 'error' for row in result['commodities'].values()))
        self.assertEqual(result['status'], 'degraded')

    def test_condition_unknown_or_used_excluded_but_retained(self):
        rows = [self.normalized('full'), self.normalized('used', state=99), self.normalized('unknown', state=None)]
        self.assertEqual(len(rows), 3)
        self.assertEqual(next(iter(c.aggregate(rows, NOW).values()))['selected']['count'], 1)
        self.assertFalse(rows[2]['full_condition'])

    def test_invalid_roll_or_price_not_used(self):
        for value in (raw(skills={}), raw(price=0), raw(price=float('nan'))):
            self.assertFalse(c.normalize_transaction(value, 'sniper')['eligible_for_comps'])

    def test_distinct_rolls_never_collapsed(self):
        rows = [self.normalized('a'), self.normalized('b', skills={'attack': 121, 'criticalChance': 18})]
        self.assertEqual(len(c.aggregate(rows, NOW)), 2)

    def test_24h_primary_excludes_older_outlier_and_recency_weights(self):
        rows = [self.normalized('a', hours=1, price=10), self.normalized('b', hours=12, price=20),
                self.normalized('c', hours=23, price=30), self.normalized('old', hours=30, price=1000)]
        roll = next(iter(c.aggregate(rows, NOW).values()))
        self.assertEqual(roll['selected_window_hours'], 24)
        self.assertEqual(roll['selected']['median'], 20)
        self.assertLess(roll['selected']['recency_weighted_price'], 20)
        self.assertEqual(roll['fallback_48h']['count'], 4)

    def test_a_sale_off_a_long_standing_listing_is_not_a_comparable(self):
        # The listing was posted under price rules that have since moved; that it happened to
        # clear inside the window says nothing about what the item is worth now.
        rows = [self.normalized('fresh-a', hours=1, price=25),
                self.normalized('fresh-b', hours=2, price=25),
                self.normalized('fresh-c', hours=3, price=25),
                self.normalized('backlog', hours=1, price=1,
                                on_market=timedelta(hours=c.MAX_TIME_ON_MARKET_HOURS + 1))]
        roll = next(iter(c.aggregate(rows, NOW).values()))
        self.assertEqual(roll['selected']['count'], 3)
        self.assertEqual(roll['selected']['median'], 25)
        self.assertEqual(roll['fallback_48h']['count'], 3)

    def test_a_listing_inside_the_window_still_counts_and_unknown_age_is_kept(self):
        rows = [self.normalized('slow', hours=1, price=10,
                                on_market=timedelta(hours=c.MAX_TIME_ON_MARKET_HOURS - 1)),
                self.normalized('quick', hours=1, price=20)]
        self.assertEqual(next(iter(c.aggregate(rows, NOW).values()))['selected']['count'], 2)
        unknown = self.normalized('unknown', hours=1, price=30)
        unknown['time_to_sell_seconds'] = None
        self.assertFalse(c.stale_listing(unknown))

    def test_a_stale_listing_is_dropped_from_the_price_but_kept_on_the_clock(self):
        """The staleness filter only ever removes slow sales, so timing with it biases low."""
        slow = timedelta(hours=c.MAX_TIME_ON_MARKET_HOURS + 4)
        rows = [self.normalized('quick', hours=1, price=20, on_market=timedelta(minutes=10)),
                self.normalized('crawler', hours=2, price=99, on_market=slow)]
        roll = next(iter(c.aggregate(rows, NOW).values()))['selected']
        # The clock counts it, so the median sits between ten minutes and four days.
        # Old behaviour reported a flat 600: the ten-minute sale, alone.
        self.assertEqual(roll['median_time_to_sell_seconds'],
                         (600 + slow.total_seconds()) / 2)
        # The price still ignores it: one comparable, and not the 99.
        self.assertEqual(roll['count'], 1)
        self.assertEqual(roll['median'], 20)
        self.assertEqual(roll['stale_excluded'], 1)

    def test_book_history_records_full_depth_and_does_not_double_a_rerun(self):
        """Intent is unrecoverable: a book not captured this run is gone for good."""
        payload = {'generated_at': c.stamp(NOW), 'commodities': {
            'case1': {'status': 'ok', 'order_book': {
                'buy_orders': [{'price': 3.5, 'quantity': 10}, {'price': 3.5, 'quantity': 5},
                               {'price': 3.4, 'quantity': 7}],
                'sell_orders': [{'price': 3.6, 'quantity': 2}]}},
            'steel': {'status': 'error'}}}
        with tempfile.TemporaryDirectory() as tmp:
            books = Path(tmp) / 'books'
            self.assertEqual(c.append_book_history(payload, books, NOW), 1)
            path = books / (NOW.date().isoformat() + '.jsonl')
            rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
            self.assertEqual(len(rows), 1)
            # Orders at one price become one rung, best first, and a failed book is skipped.
            self.assertEqual(rows[0]['case1']['b'], [[3.5, 15], [3.4, 7]])
            self.assertEqual(rows[0]['case1']['a'], [[3.6, 2]])
            self.assertNotIn('steel', rows[0])
            # The same run again replaces its line rather than sampling twice.
            c.append_book_history(payload, books, NOW)
            self.assertEqual(len(path.read_text(encoding='utf-8').splitlines()), 1)
            # A later run appends, and the file stays in time order.
            later = dict(payload, generated_at=c.stamp(NOW + timedelta(minutes=15)))
            c.append_book_history(later, books, NOW)
            stamps = [json.loads(line)['t'] for line in path.read_text(encoding='utf-8').splitlines()]
            self.assertEqual(stamps, sorted(stamps))
            self.assertEqual(len(stamps), 2)

    def test_price_shape_separates_a_roll_that_prices_an_item_from_one_that_does_not(self):
        """A knife is a commodity to 37 attack and not at 40; the advice differs and so must
        the measure."""
        def tx(roll, price, minutes=0):
            return {'eligible_for_comps': True, 'roll_key': roll, 'unit_price': price,
                    'sold_at': c.stamp(NOW - timedelta(minutes=minutes)),
                    'time_to_sell_seconds': 60, 'quality_issues': []}
        # Flat: eight rolls, all trading in the same narrow band.
        flat = []
        for r in range(20):
            for i in range(10):
                flat.append(tx('r%d' % r, 1.70 + 0.01 * (i % 5)))
        shape = c.price_shape(flat, NOW)
        self.assertTrue(shape['flat'])
        self.assertLess(shape['ratio'], c.FLAT_RATIO)
        self.assertEqual(shape['sales'], len(flat))
        # Roll-priced: the same eight rolls an octave apart.
        steep = []
        for r in range(20):
            for i in range(10):
                steep.append(tx('r%d' % r, (1 + r) * (1.0 + 0.01 * (i % 5))))
        self.assertFalse(c.price_shape(steep, NOW)['flat'])
        # The band excludes the rolls that fetch a premium, so a commodity ask is placed
        # against what it competes with rather than against a different product.
        # Two premium rolls among twenty ordinary ones: a minority by count, and the whole
        # top of the item's prices.
        mixed = list(flat) + [tx('top%d' % t, 8.0) for t in range(2) for _ in range(10)]
        band = c.price_shape(mixed, NOW)
        self.assertTrue(band['flat'])
        self.assertEqual(band['base_sales'], len(flat))
        self.assertLess(band['base_quantiles'][-1], 2.0)
        self.assertGreater(band['quantiles'][-1], 7.0)
        self.assertGreater(band['premium_above'], 1.8)
        # Too little history says nothing rather than guessing.
        self.assertIsNone(c.price_shape(flat[:10], NOW))

    def test_served_book_history_is_the_window_trimmed_to_its_top_rungs(self):
        """The capture is whole because intent cannot be recovered; the publication is cut
        to the rungs and days a reader can actually use."""
        deep = [[3.0 + i / 100, 10 + i] for i in range(9)]
        with tempfile.TemporaryDirectory() as tmp:
            books = Path(tmp) / 'books'
            books.mkdir()
            old = NOW - timedelta(hours=c.BOOK_HISTORY_HOURS + 1)
            lines = [
                {'t': c.stamp(old), 'case1': {'b': [[9.9, 1]], 'a': [[9.9, 1]]}},
                {'t': c.stamp(NOW - timedelta(hours=2)), 'case1': {'b': list(reversed(deep)), 'a': deep}},
                {'t': c.stamp(NOW - timedelta(hours=1)), 'case1': {'b': [[3.5, 15]], 'a': [[3.6, 2]]}},
            ]
            (books / (NOW.date().isoformat() + '.jsonl')).write_text(
                '\n'.join(json.dumps(line) for line in lines) + '\n', encoding='utf-8')
            served = c.build_book_history(books, NOW)
            # Older than the window is dropped; what remains is in time order.
            stamps = [row['t'] for row in served['snapshots']]
            self.assertEqual(len(stamps), 2)
            self.assertEqual(stamps, sorted(stamps))
            self.assertNotIn(c.stamp(old), stamps)
            # Depth is cut to the top rungs, best first, on both sides.
            self.assertEqual(len(served['snapshots'][0]['case1']['b']), c.BOOK_HISTORY_RUNGS)
            self.assertEqual(served['snapshots'][0]['case1']['b'][0], [3.08, 18])
            self.assertEqual(served['snapshots'][0]['case1']['a'][0], [3.0, 10])
            self.assertEqual(served['window_hours'], c.BOOK_HISTORY_HOURS)

    def test_served_book_history_is_empty_before_any_capture(self):
        with tempfile.TemporaryDirectory() as tmp:
            served = c.build_book_history(Path(tmp) / 'books', NOW)
            self.assertEqual(served['snapshots'], [])

    def test_book_history_is_skipped_when_no_commodity_reported_a_book(self):
        payload = {'generated_at': c.stamp(NOW), 'commodities': {'case1': {'status': 'error'}}}
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(c.append_book_history(payload, Path(tmp) / 'books', NOW), 0)
            self.assertFalse(list((Path(tmp) / 'books').glob('*'))) if (Path(tmp) / 'books').exists() else None

    def test_raw_sale_rows_keep_the_backlog_the_statistics_drop(self):
        # Consumers that want the wider view still get every retained row.
        category = {'item_code': 'sniper', 'name': 'Sniper', 'tier': 'elite', 'rarity': 'epic',
                    'slot': 'weapon', 'status': 'ok', 'last_success_at': c.stamp(NOW),
                    'transactions': []}
        backlog = self.normalized('backlog', hours=1, price=1,
                                  on_market=timedelta(hours=c.MAX_TIME_ON_MARKET_HOURS + 1))
        category['transactions'] = [c.pack_transaction(backlog)]
        category['rolls'] = c.aggregate([backlog], NOW)
        rows, _ = c.shard_rows('sniper', category)
        self.assertEqual(category['rolls'], {})
        self.assertEqual(len(rows), 1)

    def test_sparse_24h_uses_48h_and_prunes_old_data(self):
        rows = [self.normalized('a', hours=1, price=10), self.normalized('b', hours=30, price=20),
                self.normalized('expired', hours=49, price=100)]
        roll = next(iter(c.aggregate(rows, NOW).values()))
        self.assertEqual(roll['selected_window_hours'], 48)
        self.assertEqual(roll['selected']['median'], 15)
        self.assertTrue(roll['low_sample'])

    def test_paginated_backfill_deduplicates_and_prunes(self):
        client = SequenceClient([page([raw('a'), raw('b', hours=2)], 'cursor-a'),
                                 page([raw('b', hours=2), raw('c', hours=30), raw('old', hours=RETAINED_PAST)], 'unused')])
        result = collect_category(client, CAT, {}, NOW)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual({tx['id'] for tx in result['transactions']}, {'a', 'b', 'c'})
        self.assertEqual(client.calls[1][1]['cursor'], 'cursor-a')
        self.assertEqual(client.calls[0][1]['limit'], 100)
        self.assertEqual(result['stop_reason'], 'retention_boundary')

    def test_partial_failure_does_not_poison_initial_backfill_checkpoint(self):
        first = collect_category(SequenceClient([page([raw('a')], 'next'), c.ApiError('outage')]), CAT, {}, NOW)
        self.assertFalse(first['history_complete'])
        self.assertIsNone(first['last_success_at'])
        self.assertEqual(first['transaction_count'], 1)
        retry = SequenceClient([page([raw('a')], 'next'), page([raw('b', hours=35)])])
        result = collect_category(retry, CAT, first, NOW)
        self.assertEqual(len(retry.calls), 2)
        self.assertTrue(result['history_complete'])
        self.assertEqual(result['transaction_count'], 2)

    def test_incremental_overlap_collects_delayed_transactions(self):
        previous = collect_category(SequenceClient([page([raw('known', hours=0.5), raw('older', hours=2)])]), CAT, {}, NOW)
        previous['last_success_at'] = c.stamp(NOW - timedelta(minutes=15))
        client = SequenceClient([page([raw('new', hours=0.1), raw('known', hours=0.5)], 'next'),
                                 page([raw('late', hours=1), raw('older', hours=2)], 'unneeded')])
        result = collect_category(client, CAT, previous, NOW)
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(result['stop_reason'], f'known_history_with_{c.OVERLAP_HOURS:g}h_overlap')
        self.assertIn('late', {row['id'] for row in result['transactions']})

    def test_periodic_full_rescan_does_not_stop_at_known_id(self):
        previous = collect_category(SequenceClient([page([raw('known', hours=2)])]), CAT, {}, NOW)
        previous['last_full_scan_at'] = c.stamp(NOW - timedelta(hours=7))
        client = SequenceClient([page([raw('known', hours=2)], 'next'), page([raw('late', hours=40)])])
        result = collect_category(client, CAT, previous, NOW)
        self.assertEqual(len(client.calls), 2)
        self.assertTrue(result['full_scan'])
        self.assertEqual(result['transaction_count'], 2)

    def test_periodic_backstop_does_not_repage_the_whole_retention_window(self):
        previous = collect_category(SequenceClient([page([raw('known', hours=1)])]), CAT, {}, NOW)
        self.assertTrue(previous['history_complete'])
        previous['last_full_scan_at'] = c.stamp(NOW - timedelta(hours=7))
        client = SequenceClient([page([raw('known', hours=1)], 'n1'),
                                 page([raw('deep', hours=c.BACKSTOP_HOURS + 2)], 'n2'),
                                 page([raw('deeper', hours=100)], 'n3')])
        result = collect_category(client, CAT, previous, NOW)
        self.assertTrue(result['full_scan'])
        self.assertEqual(result['stop_reason'], f'backstop_{c.BACKSTOP_HOURS:g}h')
        self.assertEqual(len(client.calls), 2)

    def test_backstop_still_reaches_a_checkpoint_older_than_it(self):
        """An outage longer than the backstop must not leave a hole in the cache."""
        previous = collect_category(SequenceClient([page([raw('known', hours=1)])]), CAT, {}, NOW)
        self.assertTrue(previous['history_complete'])
        # Four hours since the last success, against a three hour backstop, and a full scan due.
        gap = c.BACKSTOP_HOURS + 1
        previous['last_success_at'] = c.stamp(NOW - timedelta(hours=gap))
        previous['last_full_scan_at'] = c.stamp(NOW - timedelta(hours=7))
        client = SequenceClient([page([raw('recent', hours=1)], 'n1'),
                                 page([raw('in-the-gap', hours=c.BACKSTOP_HOURS + 0.5)], 'n2'),
                                 page([raw('past-the-checkpoint', hours=gap + 1)], 'n3')])
        result = collect_category(client, CAT, previous, NOW)
        self.assertTrue(result['full_scan'])
        # It keeps paging past the backstop until the checkpoint's overlap is covered.
        self.assertEqual(len(client.calls), 3)
        ids = {row['id'] for row in result['transactions']}
        self.assertIn('in-the-gap', ids)

    def test_first_run_stops_at_the_initial_depth_and_counts_as_complete(self):
        """A fresh cache cannot page the whole retention window inside the page budget."""
        client = SequenceClient([page([raw('a', hours=1)], 'n1'),
                                 page([raw('b', hours=c.INITIAL_DEPTH_HOURS + 2)], 'n2'),
                                 page([raw('c', hours=RETAINED_PAST)], 'n3')])
        result = collect_category(client, CAT, {}, NOW)
        self.assertEqual(result['stop_reason'], f'initial_depth_{c.INITIAL_DEPTH_HOURS:g}h')
        self.assertEqual(len(client.calls), 2)
        # Complete at the depth it set out to reach; retention accumulates forward from here.
        self.assertTrue(result['history_complete'])

    def test_cache_that_never_completed_history_still_pages_to_the_boundary(self):
        first = collect_category(SequenceClient([page([raw('a')], 'next'), c.ApiError('outage')]), CAT, {}, NOW)
        self.assertFalse(first['history_complete'])
        client = SequenceClient([page([raw('a')], 'n1'),
                                 page([raw('mid', hours=c.BACKSTOP_HOURS + 2)], 'n2'),
                                 page([raw('old', hours=RETAINED_PAST)], 'n3')])
        result = collect_category(client, CAT, first, NOW)
        self.assertEqual(result['stop_reason'], 'retention_boundary')
        self.assertEqual(len(client.calls), 3)
        self.assertTrue(result['history_complete'])

    def test_failed_call_preserves_good_cache_but_expires_stale_row(self):
        previous = {'transactions': [self.normalized('fresh'), self.normalized('old', hours=RETAINED_PAST)],
                    'history_complete': True, 'last_full_scan_at': c.stamp(NOW), 'last_success_at': c.stamp(NOW)}
        result = collect_category(SequenceClient([c.ApiError('outage')]), CAT, previous, NOW)
        self.assertEqual(result['status'], 'error')
        self.assertEqual([row['id'] for row in result['transactions']], ['fresh'])
        self.assertEqual(result['last_success_at'], previous['last_success_at'])

    def test_cursor_loop_and_page_cap_are_errors(self):
        for client, cap in ((SequenceClient([page([raw()], 'same'), page([raw()], 'same')]), 10),
                            (SequenceClient([page([raw()], 'next')]), 1)):
            result = collect_category(client, CAT, {}, NOW, cap)
            self.assertEqual(result['status'], 'error')
            self.assertFalse(result['history_complete'])

    def test_malformed_page_not_silently_treated_as_empty(self):
        for payload in ({}, {'items': []}, {'items': None, 'nextCursor': None}, page([], 'bad')):
            result = collect_category(SequenceClient([payload]), CAT, {}, NOW)
            self.assertEqual(result['status'], 'error')

    def test_missing_id_timestamp_and_cross_category_fail(self):
        wrong_id, wrong_time, wrong_code = raw(), raw(), raw(code='tank')
        del wrong_id['_id']
        del wrong_time['createdAt']
        for tx in (wrong_id, wrong_time, wrong_code):
            with self.assertRaises(c.CollectionError):
                c.normalize_transaction(tx, 'sniper')

    def test_real_order_book_shape_sorted_and_preserved(self):
        payload = {'buyOrders': [{'itemCode': 'case1', 'price': 3.4, 'quantity': 4}, {'price': 3.5, 'quantity': 2}],
                   'sellOrders': [{'price': 3.7, 'quantity': 5}, {'price': 3.6, 'quantity': 2}, {'price': 3.55, 'quantity': 0}]}
        result = c.normalize_book(payload, 'case1')
        self.assertEqual((result['best_bid'], result['best_ask']), (3.5, 3.6))
        self.assertEqual(result['raw'], payload)
        with self.assertRaises(c.CollectionError):
            c.normalize_book({'changedSchema': []}, 'case1')

    def test_a_zero_priced_order_costs_itself_not_the_whole_book(self):
        """Six goods had no book at all because of orders exactly like these.

        They are real rows from the live books, left at price zero since mid-2025. The
        collector used to reject the entire book over one of them, so ammo, grain, lead,
        limestone, petroleum and woodenCase published nothing in 73 snapshots in a day.
        """
        payload = {'buyOrders': [{'itemCode': 'limestone', 'price': 0, 'quantity': 1009290},
                                 {'itemCode': 'limestone', 'price': 0.088, 'quantity': 500},
                                 {'itemCode': 'limestone', 'price': 0.09, 'quantity': 120}],
                   'sellOrders': [{'itemCode': 'limestone', 'price': 0.095, 'quantity': 80},
                                  {'itemCode': 'limestone', 'price': 0, 'quantity': 1000}]}
        book = c.normalize_book(payload, 'limestone')
        self.assertEqual((book['best_bid'], book['best_ask']), (0.09, 0.095))
        self.assertEqual(book['dropped_orders'], 2)
        self.assertEqual([o['quantity'] for o in book['buy_orders']], [120, 500])

    def test_a_book_that_is_mostly_junk_is_still_refused(self):
        """Dropping a few bad rows is cleaning; dropping most of them is pretending."""
        payload = {'buyOrders': [{'itemCode': 'grain', 'price': 0, 'quantity': 5},
                                 {'itemCode': 'grain', 'price': 0, 'quantity': 7},
                                 {'itemCode': 'grain', 'price': 0, 'quantity': 9}],
                   'sellOrders': [{'itemCode': 'grain', 'price': 1.2, 'quantity': 4}]}
        with self.assertRaises(c.CollectionError) as error:
            c.normalize_book(payload, 'grain')
        self.assertIn('mostly unusable', str(error.exception))

    def test_a_book_about_another_item_is_still_fatal(self):
        """Filtering junk must not quietly swallow the API answering about something else."""
        payload = {'buyOrders': [{'itemCode': 'wood', 'price': 1.0, 'quantity': 4}],
                   'sellOrders': []}
        with self.assertRaises(c.CollectionError):
            c.normalize_book(payload, 'grain')

    def test_only_trading_rows_reach_a_commodity_price_series(self):
        """The per-item feed is mixed. On scraps it is mostly other people's crafting."""
        rows = [trade('sale', code='scraps', money=11.908, quantity=52),
                trade('dismantle', code='scraps', money=None, kind='dismantleItem'),
                trade('craft', code='scraps', money=None, kind='craftItem'),
                trade('equipment', code='scraps', kind='itemMarket'),
                trade('free', code='scraps', money=0),
                trade('other-item', code='steel')]
        kept = [c.commodity_sale(row, 'scraps') for row in rows]
        self.assertEqual([k['id'] for k in kept if k], ['sale'])
        self.assertAlmostEqual(kept[0]['unit_price'], 11.908 / 52)
        self.assertEqual(kept[0]['quantity'], 52)

    def test_commodity_fill_carries_how_long_it_waited(self):
        sale = c.commodity_sale(trade(on_market=timedelta(hours=2)), 'steel')
        self.assertEqual(sale['time_on_market_seconds'], 7200)
        self.assertIsNone(c.commodity_sale(trade(on_market=None), 'steel')['time_on_market_seconds'])

    def test_a_fill_says_whom_each_side_traded_for(self):
        """An official buying for the treasury is not buying for themselves."""
        row = trade()
        row['buyerCountryId'] = 'country-1'
        row['sellerMuId'] = 'mu-7'
        sale = c.commodity_sale(row, 'steel')
        self.assertEqual(sale['buyer_for'], 'c:country-1')
        self.assertEqual(sale['seller_for'], 'm:mu-7')
        party = trade()
        party['sellerPartyId'] = 'party-2'
        self.assertEqual(c.commodity_sale(party, 'steel')['seller_for'], 'p:party-2')
        own = c.commodity_sale(trade(), 'steel')
        self.assertIsNone(own['buyer_for'])
        self.assertIsNone(own['seller_for'])

    def test_published_fills_carry_whom_each_side_traded_for(self):
        """Personal is null; a fill cached before the field existed is "?", not personal."""
        fresh = dict(c.commodity_sale(trade(), 'steel'), buyer_for='c:country-1')
        old = {k: v for k, v in c.commodity_sale(trade('old', hours=3), 'steel').items()
               if k not in ('buyer_for', 'seller_for')}
        shard = c.build_trades('steel', {'name': 'Steel', 'trades': [fresh, old]},
                               {'generated_at': c.stamp(NOW)})
        ix = {name: i for i, name in enumerate(shard['columns'])}
        by_time = sorted(shard['sales'], key=lambda r: r[ix['sold_at']])
        self.assertEqual((by_time[0][ix['seller_for']], by_time[0][ix['buyer_for']]), ('?', '?'))
        self.assertEqual((by_time[1][ix['seller_for']], by_time[1][ix['buyer_for']]), (None, 'c:country-1'))

    def test_commodity_trades_stop_at_known_history_and_prune_the_expired(self):
        previous = {'trades': [{'id': 'steel-new', 'sold_at': c.stamp(NOW - timedelta(hours=1)),
                                'unit_price': 1.7, 'quantity': 10, 'time_on_market_seconds': 60}]}
        client = FullClient()
        trades, pages, stop = c.collect_commodity_trades(client, 'steel', previous, NOW)
        self.assertEqual(pages, 1)
        # One page, and no cursor behind it, so the page itself ended the history.
        self.assertEqual(stop, 'end_of_history')
        # The craft row has no price and the old row is past retention; neither is kept.
        self.assertEqual([row['id'] for row in trades], ['steel-new'])

    def test_commodity_trades_publish_as_bar_rows(self):
        with contextlib.redirect_stdout(io.StringIO()):
            payload = c.collect(FullClient(), now=NOW)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            c.publish(payload, root / 'public', root / 'archive', root / 'books', NOW)
            shard = json.loads((root / 'public' / 'trades' / 'steel.json').read_text())
            # Every tradeable item gets one. Inside the block: the directory goes with it.
            self.assertEqual(len({p.stem for p in (root / 'public' / 'trades').iterdir()}),
                             len(c.COMMODITIES))
        self.assertEqual(shard['columns'],
                         ['unit_price', 'sold_at', 'quantity', 'seconds_on_market',
                          'seller_id', 'buyer_id', 'seller_for', 'buyer_for'])
        self.assertEqual(len(shard['sales']), 1)
        price, sold_at, quantity, waited, seller, buyer, seller_for, buyer_for = shard['sales'][0]
        # Both traded for themselves in the fixture.
        self.assertEqual((seller_for, buyer_for), (None, None))
        self.assertAlmostEqual(price, 204.24 / 115)
        self.assertEqual(quantity, 115)
        self.assertEqual(waited, 60)
        self.assertEqual(sold_at, int((NOW - timedelta(hours=1)).timestamp()))
        # Both sides of the fill. The game shows them and the equipment shards keep them;
        # a ledger of who traded with whom is what tells a wall from real demand.
        self.assertEqual((seller, buyer), ('fixture-seller', 'fixture-buyer'))
        # summary.json stays small by not repeating what the shards carry.
        self.assertNotIn('trades', c.build_summary(payload)['commodities']['steel'])

    def test_a_failed_trade_page_does_not_condemn_the_commodity(self):
        class NoTrades(FullClient):
            def call(self, procedure, params=None, attempts=4, timeout=None):
                if procedure == 'transaction.getPaginatedTransactions' and (params or {}).get('itemCode'):
                    raise c.ApiError('trades down')
                return super().call(procedure, params, attempts)
        with contextlib.redirect_stdout(io.StringIO()):
            result = c.collect(NoTrades(), now=NOW)
        steel = result['commodities']['steel']
        self.assertEqual(steel['status'], 'ok')
        self.assertEqual(steel['trades_status'], 'error')
        self.assertEqual(result['status'], 'ok')

    def test_a_three_commodity_cache_migrates_instead_of_being_rejected(self):
        """The failure this test exists for: schema 5 held three commodities, validate()
        compares the set, and a widened COMMODITIES made the collector reject its own cache
        on load and refuse to run at all."""
        with contextlib.redirect_stdout(io.StringIO()):
            fresh = c.collect(FullClient(), now=NOW)
        old = json.loads(json.dumps(fresh))
        old['schema_version'] = 5
        old['commodities'] = {k: v for k, v in old['commodities'].items()
                              if k in ('case1', 'scraps', 'steel')}
        with self.assertRaises(c.CollectionError):
            c.validate(old)
        with contextlib.redirect_stdout(io.StringIO()):
            migrated = c.migrate(old)
        c.validate(migrated)
        self.assertEqual(set(migrated['commodities']), set(c.COMMODITIES))
        self.assertEqual(migrated['commodities']['ammo']['trades'], [])
        # The three it already had are untouched.
        self.assertEqual(migrated['commodities']['steel']['price'],
                         fresh['commodities']['steel']['price'])

    def test_the_trade_pass_takes_the_longest_waiting_items_first(self):
        """A per-item trade query costs about fifteen seconds, so one run cannot visit
        twenty-three items. Ordering by how long each has waited is what makes the coverage
        come round without keeping a cursor."""
        commodities = {
            'steel': {'trades_fetched_at': '2026-09-09T12:00:00.000Z'},
            'ammo': {},                                    # never fetched: goes first
            'bread': {'trades_fetched_at': '2026-09-09T10:00:00.000Z'},
        }
        visited = []

        class Once(FullClient):
            def call(self, procedure, params=None, attempts=4, timeout=None):
                code = (params or {}).get('itemCode')
                if procedure == 'transaction.getPaginatedTransactions' and code:
                    visited.append(code)
                return super().call(procedure, params, attempts)

        with patch.object(c, 'COMMODITY_TRADE_BUDGET_SECONDS', 0.0):
            c.collect_commodity_trades_all(Once(), commodities, NOW)
        # Nothing had time, but the skip is honest and the run is unharmed.
        self.assertEqual(visited, [])
        self.assertTrue(all(row['trades_status'] == 'skipped' for row in commodities.values()))

        visited.clear()
        c.collect_commodity_trades_all(Once(), commodities, NOW)
        self.assertEqual(visited[0], 'ammo')      # never fetched
        self.assertEqual(visited[1], 'bread')     # then the oldest

    def test_a_slow_item_does_not_spend_the_whole_trade_slice(self):
        """What the live run did: two items timed out, four attempts each at a thirty
        second timeout plus backoff, and the slice was gone before a third was reached."""
        seen = []

        class Slow(FullClient):
            def call(self, procedure, params=None, attempts=4, timeout=None):
                if procedure == 'transaction.getPaginatedTransactions':
                    seen.append(attempts)
                return super().call(procedure, params, attempts)

        c.collect_commodity_trades_all(Slow(), {'ammo': {}}, NOW)
        self.assertTrue(seen)
        self.assertTrue(all(a == c.COMMODITY_TRADE_ATTEMPTS for a in seen))
        self.assertLess(c.COMMODITY_TRADE_ATTEMPTS, 4)

    def test_a_failing_item_gives_up_its_place_at_the_head_of_the_queue(self):
        """The live shape: the first item times out, the slice is gone, and the rest are
        skipped. Ordering on the last success left the timing-out item first the next run
        too, so it spent the slice again and nothing behind it was ever reached."""
        commodities = {'ammo': {}, 'bread': {}, 'steel': {}}
        visited = []

        class Slow(FullClient):
            def call(self, procedure, params=None, attempts=4, timeout=None):
                code = (params or {}).get('itemCode')
                if procedure == 'transaction.getPaginatedTransactions':
                    visited.append(code)
                    time.sleep(0.02)
                    if code == 'ammo':
                        raise c.ApiError('transaction.getPaginatedTransactions: network '
                                         'request failed (TimeoutError)', 503)
                return super().call(procedure, params, attempts)

        with patch.object(c, 'COMMODITY_TRADE_BUDGET_SECONDS', 0.01):
            c.collect_commodity_trades_all(Slow(), commodities, NOW)
        self.assertEqual(visited, ['ammo'])       # the slice bought exactly one attempt
        self.assertEqual(commodities['ammo']['trades_status'], 'error')
        self.assertEqual(commodities['bread']['trades_status'], 'skipped')

        visited.clear()
        with patch.object(c, 'COMMODITY_TRADE_BUDGET_SECONDS', 0.01):
            c.collect_commodity_trades_all(Slow(), commodities, NOW)
        self.assertEqual(visited, ['bread'])      # the next run continues, it does not restart

    def test_a_fill_gets_both_players_names_not_just_their_ids(self):
        """The game shows PartyBanana sold to WINSTONTURTLE. The rows carry only hex, so a
        ledger is unreadable until the ids are resolved."""
        with contextlib.redirect_stdout(io.StringIO()):
            payload = c.collect(FullClient(), now=NOW)
        users = payload['users']
        self.assertTrue(users)
        seller = payload['commodities']['steel']['trades'][0]['seller_id']
        self.assertEqual(users[seller]['username'], 'player-' + seller[-4:])
        self.assertEqual(users[seller]['fetched_at'], c.stamp(NOW))

    def test_a_name_already_known_is_not_looked_up_again(self):
        """There is no batch shape, so every name costs a request. A name is also not a
        price: it does not go stale in fifteen minutes."""
        asked = []

        class Counting(FullClient):
            def call(self, procedure, params=None, attempts=4, timeout=None):
                if procedure == 'user.getUserLite':
                    asked.append((params or {}).get('userId'))
                return super().call(procedure, params, attempts)

        client = Counting()
        with contextlib.redirect_stdout(io.StringIO()):
            payload = c.collect(client, now=NOW)
        first = len(asked)
        self.assertTrue(first)

        asked.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            again = c.collect(client, previous=payload, now=NOW)
        self.assertEqual(asked, [])
        self.assertEqual(again['users'], payload['users'])

        # Past the refresh window the same account is asked again, because a player can rename.
        later = NOW + timedelta(days=c.USER_NAME_REFRESH_DAYS + 1)
        c.collect_user_names(client, payload, payload['users'], later)
        self.assertTrue(asked)

    def test_an_account_no_longer_trading_still_gets_its_name_rechecked(self):
        """A renamed or deleted account that stopped trading would keep its old name forever."""
        asked = []

        class Renamed(FullClient):
            def call(self, procedure, params=None, attempts=4, timeout=None):
                if procedure == 'user.getUserLite':
                    asked.append((params or {}).get('userId'))
                    return {'username': 'anon_X', 'country': 'uk'}
                return super().call(procedure, params, attempts)

        old = c.stamp(NOW - timedelta(days=c.USER_NAME_REFRESH_DAYS + 3))
        users = c.collect_user_names(Renamed(), {}, {'gone': {'username': 'Bandito', 'country': 'uk', 'fetched_at': old},
                                                     'fresh': {'username': 'Kept', 'country': 'uk', 'fetched_at': c.stamp(NOW)}}, NOW)
        self.assertEqual(asked, ['gone'])
        self.assertEqual(users['gone']['username'], 'anon_X')
        self.assertEqual(users['fresh']['username'], 'Kept')

    def test_fighters_get_a_few_lookups_after_the_traders(self):
        """Fighters who never trade are named a few per run, busiest first, and only if their
        country is still unknown."""
        asked = []

        class Named(FullClient):
            def call(self, procedure, params=None, attempts=4, timeout=None):
                if procedure == 'user.getUserLite':
                    asked.append((params or {}).get('userId'))
                    return {'username': 'f_' + params['userId'], 'country': 'uk'}
                return super().call(procedure, params, attempts)

        known = {'old': {'username': 'Old', 'country': 'fr', 'fetched_at': c.stamp(NOW)}}
        many = ['old'] + [f'f{i}' for i in range(c.FIGHTER_NAMES_PER_RUN + 10)]
        users = c.collect_user_names(Named(), {}, known, NOW, fighters=many)
        self.assertEqual(asked, many[1:c.FIGHTER_NAMES_PER_RUN + 1])
        self.assertEqual(users['f0']['country'], 'uk')
        self.assertEqual(users['old']['country'], 'fr')

    def test_a_placeholder_order_does_not_outrank_every_real_account(self):
        """One unit of fish parked at 999999 outweighed the whole game when the ranking
        weighed orders by notional, and it would have been named first every run."""
        payload = {'commodities': {'fish': {
            'price': 3.5,
            'order_book': {'sell_orders': [{'user': 'parked', 'price': 999999.0, 'quantity': 1},
                                           {'user': 'real', 'price': 3.55, 'quantity': 4000}],
                           'buy_orders': []}}}}
        self.assertEqual(c.name_candidates(payload), ['real'])

    def test_a_missing_name_does_not_stop_the_rest(self):
        """A name that does not arrive is not an outage; the ledger shows the id until a
        later run gets it."""
        class Broken(FullClient):
            def call(self, procedure, params=None, attempts=4, timeout=None):
                if procedure == 'user.getUserLite':
                    raise c.ApiError('user.getUserLite: network request failed', 503)
                return super().call(procedure, params, attempts)

        with contextlib.redirect_stdout(io.StringIO()):
            payload = c.collect(Broken(), now=NOW)
        self.assertEqual(payload['users'], {})
        self.assertEqual(payload['status'], 'ok')

    def test_names_publish_as_their_own_file(self):
        with contextlib.redirect_stdout(io.StringIO()):
            payload = c.collect(FullClient(), now=NOW)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            c.publish(payload, root / 'public', root / 'archive', root / 'books', NOW)
            shard = json.loads((root / 'public' / 'users.json').read_text())
        self.assertEqual(shard['columns'], ['username', 'country', 'fetched_at'])
        self.assertEqual(shard['user_count'], len(payload['users']))
        uid = next(iter(shard['users']))
        name, country, fetched = shard['users'][uid]
        self.assertEqual(name, payload['users'][uid]['username'])
        self.assertEqual(country, 'ct-1')
        self.assertEqual(fetched, c.stamp(NOW))

    def test_the_flow_summary_is_small_enough_to_be_read_on_load(self):
        """The trade shards are the whole truth and thirteen megabytes of it. A page drawing
        one row per good should not have to read them."""
        with contextlib.redirect_stdout(io.StringIO()):
            payload = c.collect(FullClient(), now=NOW)
        flow = c.build_flow(payload, NOW)
        self.assertEqual(set(flow['goods']), set(c.COMMODITIES))
        self.assertEqual(flow['windows'], list(c.FLOW_WINDOWS))
        steel = flow['goods']['steel']
        self.assertEqual(steel['windows']['48']['fills'], 1)
        self.assertEqual(steel['windows']['48']['units'], 115)
        # The fixture's fill sits exactly an hour back, so it is inside the hour window and
        # every wider one: the windows nest rather than partition.
        self.assertEqual(steel['windows']['1']['fills'], 1)
        self.assertEqual(steel['windows']['6']['fills'], 1)
        self.assertLessEqual(steel['span_hours'], max(c.FLOW_WINDOWS))

    def test_fills_are_split_into_bought_and_sold_against_the_book_before_them(self):
        """A fill above the mid of the last book read before it was bought, below it sold; at
        the mid or with no book it follows the price move from the fill before."""
        t0 = NOW - timedelta(hours=1)
        series = [(t0 - timedelta(minutes=5), {"steel": 1.0})]
        row = lambda m, price, qty=10: {"code": "steel", "t": t0 + timedelta(minutes=m), "gold": price * qty, "qty": qty}
        rows = [row(0, 1.02), row(1, 0.98), row(2, 1.00), row(3, 1.00)]
        sides = c.fill_sides(rows, series)
        self.assertEqual([sides.get(id(r)) for r in rows], ["b", "s", "b", "b"])
        # no book read yet: the first fill cannot be placed, then the tick rule takes over
        bare = [row(0, 1.0), row(1, 1.1), row(2, 1.05), row(3, 1.05)]
        sides = c.fill_sides(bare, [])
        self.assertEqual([sides.get(id(r)) for r in bare], [None, "b", "s", "s"])

    def test_the_scrap_summary_buckets_a_weeks_gear_prices_by_rarity(self):
        with contextlib.redirect_stdout(io.StringIO()):
            payload = c.collect(FullClient(), now=NOW)
        scrap = c.build_scrap(payload, NOW)
        self.assertEqual(set(scrap["rarities"]), set(c.SCRAP_YIELDS))
        total = 0
        for rarity, row in scrap["rarities"].items():
            self.assertEqual(row["scraps"], c.SCRAP_YIELDS[rarity])
            self.assertEqual(row["sales"], sum(n for _, n in row["prices"]))
            self.assertEqual([p for p, _ in row["prices"]], sorted(p for p, _ in row["prices"]))
            self.assertEqual([r[1] for r in row["recent"]], sorted(r[1] for r in row["recent"]))
            self.assertLessEqual(len(row["recent"]), c.SCRAP_RECENT_KEEP)
            total += row["sales"]
        self.assertGreater(total, 0)
        # nothing older than the week is counted
        later = c.build_scrap(payload, NOW + timedelta(days=30))
        self.assertEqual(sum(r["sales"] for r in later["rarities"].values()), 0)

    def test_the_scrap_summary_prices_each_sale_against_the_scrap_bid_of_its_time(self):
        with contextlib.redirect_stdout(io.StringIO()):
            payload = c.collect(FullClient(), now=NOW)
        bare = c.build_scrap(payload, NOW)
        self.assertTrue(all(not r["then"] for r in bare["rarities"].values()))
        self.assertTrue(all(row[3] is None for r in bare["rarities"].values() for row in r["recent"]))
        with tempfile.TemporaryDirectory() as books:
            # a reading every hour through the week, the bid 0.25 throughout
            for h in range(c.SCRAP_WINDOW_HOURS + 2, -1, -1):
                at = NOW - timedelta(hours=h)
                path = Path(books) / f"{at.date().isoformat()}.jsonl"
                with path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"t": c.stamp(at), "scraps": {"b": [[0.25, 100]], "a": [[0.26, 100]]}}) + "\n")
            scrap = c.build_scrap(payload, NOW, books)
        self.assertGreater(scrap["bids"], 0)
        for rarity, row in scrap["rarities"].items():
            self.assertEqual(sum(n for _, _, n in row["then"]), row["sales"])
            self.assertEqual(sum(h[0] for h in row["hours"]), row["sales"])
            self.assertEqual(sum(i[1] for i in row["items"]), row["sales"])
            self.assertTrue(all(b == 0.25 for _, b, _ in row["then"]))
            self.assertTrue(all(r[3] == 0.25 for r in row["recent"]))
            self.assertEqual(sum(h[1] for h in row["hours"]), sum(i[4] for i in row["items"]))

    def test_the_flow_summary_counts_bought_and_sold_units(self):
        with contextlib.redirect_stdout(io.StringIO()):
            payload = c.collect(FullClient(), now=NOW)
        with tempfile.TemporaryDirectory() as books:
            flow = c.build_flow(payload, NOW, books)
        w = flow['goods']['steel']['windows']['48']
        self.assertIn('bought', w)
        self.assertIn('sold', w)
        self.assertLessEqual(w['bought'] + w['sold'], w['units'])

    def test_the_flow_summary_dates_the_fills_apart_from_the_file(self):
        """Prices and the book are re-read every run; fills are read a few goods at a time.
        So the file's own timestamp is the freshness of half of what it carries, and a
        reader shown only that draws hour-old velocity under a five-minute-old heading."""
        with contextlib.redirect_stdout(io.StringIO()):
            payload = c.collect(FullClient(), now=NOW)
        # One good measured this run, one measured two hours ago, one never measured at all.
        payload['commodities']['steel']['trades_fetched_at'] = c.stamp(NOW)
        payload['commodities']['iron'].update(trades_status='skipped',
                                              trades_fetched_at=c.stamp(NOW - timedelta(hours=2)))
        payload['commodities']['coca'].update(trades_status='error', trades_fetched_at=None)
        flow = c.build_flow(payload, NOW)
        self.assertEqual(flow['goods']['steel']['trades_age_minutes'], 0)
        self.assertEqual(flow['goods']['iron']['trades_age_minutes'], 120)
        self.assertEqual(flow['goods']['iron']['trades_status'], 'skipped')
        # Never measured is not "measured, and zero": a reader has to be able to tell a
        # quiet market from one nobody has looked at.
        self.assertIsNone(flow['goods']['coca']['trades_age_minutes'])
        fresh = flow['trades_freshness']
        self.assertEqual(fresh['goods'], len(c.COMMODITIES))
        self.assertLess(fresh['measured'], fresh['goods'])
        self.assertEqual(fresh['newest_minutes'], 0)
        self.assertGreaterEqual(fresh['oldest_minutes'], 120)

    def test_a_thin_item_asks_for_a_page_it_can_actually_be_sent(self):
        """A hundred rows an item is what the quiet goods died on: the server walks the
        whole week to find that many trading rows for oil or paper, and the request timed
        out on every run, so the market page drew their silence as a quiet market. Smaller
        pages, more of them, and a shorter clock on each so a dead item costs the pass a
        fraction of what it did."""
        seen = []

        class Watcher(FullClient):
            def call(self, procedure, params=None, attempts=4, timeout=None):
                if procedure == 'transaction.getPaginatedTransactions' and \
                        (params or {}).get('itemCode') in c.COMMODITIES:
                    seen.append((params.get('limit'), attempts, timeout))
                return FullClient.call(self, procedure, params, attempts, timeout)

        with contextlib.redirect_stdout(io.StringIO()):
            c.collect(Watcher(), now=NOW)
        self.assertTrue(seen)
        limits = {row[0] for row in seen}
        self.assertEqual(limits, {c.COMMODITY_TRADE_LIMIT})
        self.assertLess(c.COMMODITY_TRADE_LIMIT, 100)
        # The ceiling stays where a fifteen minute gap on the busiest item needs it.
        self.assertGreaterEqual(c.COMMODITY_TRADE_LIMIT * c.COMMODITY_TRADE_PAGES, 200)
        for _, attempts, timeout in seen:
            self.assertEqual(attempts, c.COMMODITY_TRADE_ATTEMPTS)
            self.assertEqual(timeout, c.COMMODITY_TRADE_TIMEOUT_SECONDS)
        # What one dead item may cost the slice, against a 330 second pass.
        self.assertLess(c.COMMODITY_TRADE_ATTEMPTS * c.COMMODITY_TRADE_TIMEOUT_SECONDS,
                        c.COMMODITY_TRADE_BUDGET_SECONDS / 8)

    def test_a_request_may_be_given_a_shorter_clock_than_the_default(self):
        """The slice-bound callers need their own timeout; everyone else keeps thirty
        seconds, and a request never outlives the run's own deadline."""
        client = c.Client(c.GATEWAY, max_seconds=600)
        captured = []

        class Opener:
            def open(self, request, timeout=None):
                captured.append(timeout)
                raise TimeoutError('no')

        with patch.object(c, 'build_opener', lambda *a: Opener()):
            for kwargs in ({}, {'timeout': 10}):
                with self.assertRaises(c.ApiError):
                    client.call('itemTrading.getPrices', attempts=1, **kwargs)
        self.assertEqual(captured[0], c.REQUEST_TIMEOUT_SECONDS)
        self.assertEqual(captured[1], 10)

    def test_running_out_of_time_does_not_erase_why_an_item_failed(self):
        """A good that never returns a page publishes a zero, which reads as a quiet market.
        The reason used to be written into trades_error and then overwritten by the next
        run's "out of time", so nothing survived to say the item was broken rather than
        idle."""
        commodities = {'steel': {'trades_status': 'error', 'trades_error': 'HTTP 500',
                                 'trades_turn': 4}}
        client = FullClient()
        client.deadline = time.monotonic()  # No time at all: every good is skipped.
        with contextlib.redirect_stdout(io.StringIO()):
            c.collect_commodity_trades_all(client, commodities, NOW)
        self.assertEqual(commodities['steel']['trades_status'], 'skipped')
        self.assertEqual(commodities['steel']['trades_error'], 'HTTP 500')
        self.assertIn('next run', commodities['steel']['trades_skip_reason'])

    def test_the_roster_lets_a_reader_cut_the_percentile_themselves(self):
        """A page marking orders in a live book needs the accounts, not just how many there
        are, and should not have to ask again to narrow from the tenth to the first."""
        with contextlib.redirect_stdout(io.StringIO()):
            payload = c.collect(FullClient(), now=NOW)
        flow = c.build_flow(payload, NOW)
        roster = flow['whale_roster']
        self.assertEqual(roster['columns'], ['user', 'gold'])
        self.assertEqual(len(roster['ranked']), flow['whale_accounts'][str(max(c.FLOW_PERCENTILES))]['whales'])
        gold = [row[1] for row in roster['ranked']]
        self.assertEqual(gold, sorted(gold, reverse=True))
        # Narrowing is a slice of the same list, not a different set.
        narrow = flow['whale_accounts'][str(min(c.FLOW_PERCENTILES))]['whales']
        self.assertLessEqual(narrow, len(roster['ranked']))

    def test_a_cache_written_before_wooden_case_existed_still_loads(self):
        """The game added woodenCase after the list was written. validate() checks the
        commodity set exactly, so without a version bump and a seed the collector would
        reject its own cache and stop rather than collect the one it is missing."""
        with contextlib.redirect_stdout(io.StringIO()):
            payload = c.collect(FullClient(), now=NOW)
        self.assertIn('woodenCase', payload['commodities'])
        older = copy.deepcopy(payload)
        older['schema_version'] = 6
        del older['commodities']['woodenCase']
        with contextlib.redirect_stdout(io.StringIO()):
            migrated = c.migrate(older)
        self.assertIn('woodenCase', migrated['commodities'])
        self.assertEqual(migrated['commodities']['woodenCase']['name'], 'Wooden Case')
        c.validate(migrated)

    def test_a_one_off_counterparty_is_not_a_whale(self):
        """Rank purely by gold and whoever happened to be on the other side of one large
        fill outranks the people who trade all day."""
        rows = [{'code': 'steel', 'gold': 9000.0, 'qty': 1, 'seller_id': 'regular',
                 'buyer_id': 'passer-by', 't': NOW}]
        for i in range(4):
            rows.append({'code': 'scraps' if i % 2 else 'steel', 'gold': 100.0, 'qty': 1,
                         'seller_id': 'regular', 'buyer_id': 'other-' + str(i), 't': NOW})
        members, qualified, take, ranked, accounts = c.whale_ranking(rows, 50)
        self.assertIn('regular', members)
        self.assertNotIn('passer-by', members)
        self.assertEqual(qualified, 1)
        self.assertEqual(ranked, ['regular'])
        self.assertGreater(accounts['passer-by']['gold'], accounts['regular']['gold'] / 2)

    def test_the_span_is_the_history_held_not_the_window_asked_for(self):
        """Dividing one hour of rows by forty-eight made a fresh cache read as a market on
        fire."""
        with contextlib.redirect_stdout(io.StringIO()):
            payload = c.collect(FullClient(), now=NOW)
        for row in payload['commodities'].values():
            for trade in row.get('trades') or []:
                trade['sold_at'] = c.stamp(NOW - timedelta(minutes=30))
        flow = c.build_flow(payload, NOW)
        self.assertEqual(flow['goods']['steel']['span_hours'], 1.0)
        v = flow['goods']['steel']['vwap_today']
        if v:  # the fixture's fill is an hour old, so today unless the test runs just after midnight
            self.assertGreater(v['price'], 0)
            self.assertGreater(v['units'], 0)

    def aged_payload(self):
        """The fixture's only fill is an hour old, so it belongs to today and is correctly
        skipped. Archiving is about completed days, so the fill is moved back into one."""
        with contextlib.redirect_stdout(io.StringIO()):
            payload = c.collect(FullClient(), now=NOW)
        when = NOW - timedelta(days=1)
        for row in payload['commodities'].values():
            for trade in row.get('trades') or []:
                trade['sold_at'] = c.stamp(when)
        return payload, when.date().isoformat()

    def test_commodity_fills_survive_the_rolling_window(self):
        """The window forgets: seven days back a fill is gone from the cache and from the
        shard, and until now nothing kept it."""
        payload, yesterday = self.aged_payload()
        days = c.build_trade_archive(payload, NOW)
        self.assertIn(yesterday, days)
        # Today is still accumulating, so it is never written.
        self.assertNotIn(NOW.date().isoformat(), days)
        record = days[yesterday]
        self.assertEqual(record['columns'], list(c.TRADE_ARCHIVE_COLUMNS))
        self.assertEqual(record['sale_count'], len(record['sales']))
        row = record['sales'][0]
        self.assertIn(record['items'][row[0]], c.COMMODITIES)
        self.assertEqual(record['users'][row[5]], 'fixture-seller')
        self.assertEqual(record['users'][row[6]], 'fixture-buyer')
        self.assertTrue(0 <= row[2] < 86400)

    def test_a_written_day_is_never_written_again(self):
        """An archive that rewrites is not an archive. Sorting on a precision the file does
        not keep made the same day come out in a different order every run."""
        payload, _ = self.aged_payload()
        with tempfile.TemporaryDirectory() as tmp:
            first = c.write_trade_archive(payload, tmp, NOW)
            self.assertTrue(first)
            self.assertEqual(c.write_trade_archive(payload, tmp, NOW), 0)
            self.assertEqual(c.write_trade_archive(payload, tmp, NOW), 0)

    def test_merging_a_day_keeps_every_fill_from_both_halves(self):
        """A run that missed rows should be able to fill them in later without losing what
        is already there."""
        payload, yesterday = self.aged_payload()
        day = c.build_trade_archive(payload, NOW)[yesterday]
        half = len(day['sales']) // 2 or 1
        left = dict(day, sales=day['sales'][:half], sale_count=half)
        right = dict(day, sales=day['sales'][half:], sale_count=len(day['sales']) - half)
        merged = c.merge_trade_days(left, right)
        self.assertEqual(merged['sale_count'], len(day['sales']))
        self.assertEqual({r[-1] for r in merged['sales']}, {r[-1] for r in day['sales']})

    def test_the_archive_keeps_whom_each_side_traded_for(self):
        """A week on, the archive was the only record of a fill and it had forgotten which
        side was a treasury's. The labels ride along; the id keeps its place so old rows
        still join."""
        payload, yesterday = self.aged_payload()
        trades = [t for row in payload['commodities'].values() for t in row.get('trades') or []]
        trades[0]['seller_for'], trades[0]['buyer_for'] = None, 'c:fixture-country'
        for t in trades[1:]:
            t.pop('seller_for', None); t.pop('buyer_for', None)
        day = c.build_trade_archive(payload, NOW)[yesterday]
        cols = day['columns']
        self.assertEqual(cols.index('id'), c.ARCHIVE_ID)
        by_id = {r[c.ARCHIVE_ID]: r for r in day['sales']}
        first = by_id[trades[0]['id']]
        self.assertIsNone(first[cols.index('seller_for')])
        self.assertEqual(first[cols.index('buyer_for')], 'c:fixture-country')
        if len(trades) > 1:
            self.assertEqual(by_id[trades[1]['id']][cols.index('buyer_for')], '?')
        # A day written before the labels existed gains them, and keeps them when a later
        # run only knows "?".
        old = dict(day, sales=[r[:8] for r in day['sales']], columns=list(c.TRADE_ARCHIVE_COLUMNS[:8]))
        merged = c.merge_trade_days(old, day)
        self.assertEqual({r[c.ARCHIVE_ID]: r for r in merged['sales']}[trades[0]['id']][c.ARCHIVE_BUYER_FOR], 'c:fixture-country')
        unknown = dict(day, sales=[r[:8] + ['?', '?'] for r in day['sales']])
        kept = c.merge_trade_days(merged, unknown)
        self.assertEqual({r[c.ARCHIVE_ID]: r for r in kept['sales']}[trades[0]['id']][c.ARCHIVE_BUYER_FOR], 'c:fixture-country')
        self.assertEqual(kept['columns'], list(c.TRADE_ARCHIVE_COLUMNS))

    def test_hourly_bars_are_open_high_low_close_and_volume(self):
        h = 1_790_000_000 - 1_790_000_000 % 3600
        bars = c.bars_from_fills([(h + 50, 2.0, 10), (h + 10, 1.0, 5), (h + 30, 3.0, 1),
                                  (h + 3600 + 5, 2.5, 4), (h + 20, 0, 99)])
        self.assertEqual(bars[0], [h, 1.0, 3.0, 1.0, 2.0, 16, 28.0, 3])
        self.assertEqual(bars[1], [h + 3600, 2.5, 2.5, 2.5, 2.5, 4, 10.0, 1])

    def test_candles_join_the_archive_to_today(self):
        """Archived days become bars once and are kept; today's fills come from the cache, so
        the chart runs from the first archived day to the latest run."""
        payload, yesterday = self.aged_payload()
        code, row = next((k, r) for k, r in payload['commodities'].items() if r.get('trades'))
        today = dict(row['trades'][0], id='today-fill', sold_at=c.stamp(NOW - timedelta(minutes=5)), unit_price=9.0)
        row['trades'].append(today)
        with tempfile.TemporaryDirectory() as tmp:
            c.write_trade_archive(payload, tmp, NOW)
            self.assertEqual(c.write_candle_days(tmp, NOW), 1)
            self.assertTrue((Path(tmp) / 'candles' / f'{yesterday}.json').exists())
            self.assertEqual(c.write_candle_days(tmp, NOW), 0)
            out = c.build_candles(payload, tmp, NOW)
            bars = out[code]['bars']
            self.assertEqual(out[code]['columns'], list(c.CANDLE_COLUMNS))
            days = {datetime.fromtimestamp(b[0], timezone.utc).date().isoformat() for b in bars}
            self.assertEqual(days, {yesterday, NOW.date().isoformat()})
            self.assertEqual(bars[-1][4], 9.0)
            self.assertEqual([b[0] for b in bars], sorted({b[0] for b in bars}))

    def test_a_flaky_book_on_a_supplementary_commodity_does_not_redden_the_run(self):
        """With three commodities a failed book was worth a red run. With twenty-three one
        of them fails most runs, and a signal that cries every run stops being read."""
        class FlakyBook(FullClient):
            def call(self, procedure, params=None, attempts=4, timeout=None):
                if procedure == 'tradingOrder.getTopOrders' and (params or {}).get('itemCode') == 'wood':
                    raise c.CollectionError('network request failed')
                return super().call(procedure, params, attempts)

        with contextlib.redirect_stdout(io.StringIO()):
            result = c.collect(FlakyBook(), now=NOW)
        self.assertEqual(result['commodities']['wood']['status'], 'error')
        self.assertEqual(result['health']['degraded_commodities'], ['wood'])
        self.assertEqual(result['health']['failed_commodities'], [])
        self.assertEqual(result['status'], 'ok')

    def test_a_commodity_the_calculator_needs_still_reddens_the_run(self):
        class NoScraps(FullClient):
            def call(self, procedure, params=None, attempts=4, timeout=None):
                if procedure == 'tradingOrder.getTopOrders' and (params or {}).get('itemCode') == 'scraps':
                    raise c.CollectionError('network request failed')
                return super().call(procedure, params, attempts)

        with contextlib.redirect_stdout(io.StringIO()):
            result = c.collect(NoScraps(), now=NOW)
        self.assertEqual(result['health']['failed_commodities'], ['scraps'])
        self.assertEqual(result['status'], 'degraded')

    def test_require_healthy_ignores_a_supplementary_commodity_without_a_book(self):
        """The run said ok and the workflow still went red: --require-healthy demanded a
        price and a book from all twenty-three."""
        with contextlib.redirect_stdout(io.StringIO()):
            payload = c.collect(FullClient(), now=NOW)
        payload['commodities']['wood'].update(status='error', errors=['network request failed'])
        payload['commodities']['wood'].pop('order_book', None)
        c.validate(payload, require_healthy=True, current_time=NOW)   # does not raise

        payload['commodities']['scraps'].pop('order_book', None)
        with self.assertRaises(c.CollectionError):
            c.validate(payload, require_healthy=True, current_time=NOW)

    def test_the_trade_pass_never_starves_the_equipment_scan(self):
        """The failure this test exists for: the trades ran first, spent the whole run
        budget on twenty-three cold items, and all thirty-six categories collected nothing.
        The trades go last now, and stop while a reserve remains."""
        class Timed(FullClient):
            deadline = 0.0  # already past: no run time left at all

        with contextlib.redirect_stdout(io.StringIO()):
            result = c.collect(Timed(), now=NOW)
        self.assertEqual(result['health']['categories_ok'], 36)
        self.assertTrue(all(row['trades_status'] == 'skipped'
                            for row in result['commodities'].values()))
        # Skipping is not an outage: prices and books landed, so the run is healthy.
        self.assertEqual(result['status'], 'ok')

    def test_a_sale_newer_than_the_run_clock_is_left_for_the_next_run(self):
        """A long run keeps paging while the market keeps trading. Raising on that aborted
        the whole item for a row that was merely early."""
        class Early(FullClient):
            def call(self, procedure, params=None, attempts=4, timeout=None):
                if procedure == 'transaction.getPaginatedTransactions' and (params or {}).get('itemCode'):
                    return page([trade('future', code='steel', hours=-1),
                                 trade('steel-now', code='steel', hours=1)])
                return super().call(procedure, params, attempts)

        trades, _, _ = c.collect_commodity_trades(Early(), 'steel', {}, NOW)
        self.assertEqual([row['id'] for row in trades], ['steel-now'])

    def test_commodity_failure_retains_price_and_timestamp(self):
        previous = {'case1': {'price': 3.5, 'price_fetched_at': c.stamp(NOW - timedelta(hours=1))}}
        client = SequenceClient([c.ApiError('prices down')]
                                + [c.ApiError('books down'), c.ApiError('trades down')] * len(c.COMMODITIES))
        result = c.collect_commodities(client, previous, NOW)
        self.assertEqual(result['case1']['price'], 3.5)
        self.assertEqual(result['case1']['price_fetched_at'], previous['case1']['price_fetched_at'])
        self.assertEqual(result['case1']['status'], 'error')

    def test_expired_commodity_price_not_carried_forward(self):
        previous = {'case1': {'price': 3.5, 'price_fetched_at': c.stamp(NOW - timedelta(hours=RETAINED_PAST))}}
        client = SequenceClient([c.ApiError('prices down')]
                                + [c.ApiError('books down'), c.ApiError('trades down')] * len(c.COMMODITIES))
        self.assertNotIn('price', c.collect_commodities(client, previous, NOW)['case1'])

    def test_failed_category_makes_whole_output_degraded(self):
        class BrokenClient(FullClient):
            def call(self, procedure, params=None, attempts=4, timeout=None):
                if procedure == 'transaction.getPaginatedTransactions':
                    raise c.ApiError('outage')
                return super().call(procedure, params, attempts)
        with contextlib.redirect_stdout(io.StringIO()):
            output = c.collect(BrokenClient(), now=NOW)
        self.assertEqual(output['status'], 'degraded')
        self.assertIsNone(output['updated_at'])
        self.assertEqual(len(output['health']['failed_categories']), 36)
        c.validate(output)
        with self.assertRaises(c.CollectionError):
            c.validate(output, True, NOW)

    def _books(self, tmp, rows):
        """rows: (hours_before_now, {code: (bid, ask)})"""
        path = Path(tmp) / 'books'
        path.mkdir(parents=True, exist_ok=True)
        by_day = {}
        for hours, sides in rows:
            when = NOW - timedelta(hours=hours)
            snap = {'t': c.stamp(when)}
            for code, (bid, ask) in sides.items():
                snap[code] = {}
                if bid is not None:
                    snap[code]['b'] = [[bid, 10]]
                if ask is not None:
                    snap[code]['a'] = [[ask, 10]]
            by_day.setdefault(when.date().isoformat(), []).append(json.dumps(snap))
        for day, lines in by_day.items():
            (path / (day + '.jsonl')).write_text("\n".join(lines) + "\n", encoding='utf-8')
        return path

    def test_trend_measures_the_mid_over_each_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            books = self._books(tmp, [
                (0, {'scraps': (0.99, 1.01)}),      # mid 1.00 now
                (4, {'scraps': (0.79, 0.81)}),      # mid 0.80 -> +25%
                (12, {'scraps': (1.24, 1.26)}),     # mid 1.25 -> -20%
                (24, {'scraps': (0.49, 0.51)}),     # mid 0.50 -> +100%
                (48, {'scraps': (1.99, 2.01)}),     # mid 2.00 -> -50%
                (168, {'scraps': (0.39, 0.41)}),    # mid 0.40 -> +150%
            ])
            t = c.build_trend(books, NOW)
            self.assertEqual(t['measure'], 'mid')
            w = t['goods']['scraps']['windows']
            self.assertEqual(t['goods']['scraps']['mid'], 1.0)
            self.assertAlmostEqual(w['4']['pct'], 25.0, places=3)
            self.assertAlmostEqual(w['12']['pct'], -20.0, places=3)
            self.assertAlmostEqual(w['24']['pct'], 100.0, places=3)
            self.assertAlmostEqual(w['48']['pct'], -50.0, places=3)
            self.assertAlmostEqual(w['168']['pct'], 150.0, places=3)

    def test_trend_reaches_from_half_an_hour_to_a_month(self):
        with tempfile.TemporaryDirectory() as tmp:
            books = self._books(tmp, [
                (0, {'scraps': (0.99, 1.01)}),      # mid 1.00 now
                (0.5, {'scraps': (0.49, 0.51)}),    # +100%
                (1, {'scraps': (1.99, 2.01)}),      # -50%
                (4, {'scraps': (0.79, 0.81)}),      # +25%
                (720, {'scraps': (0.39, 0.41)}),    # +150%
            ])
            t = c.build_trend(books, NOW)
            w = t['goods']['scraps']['windows']
            self.assertIn('0.5', t['windows_hours'])
            self.assertAlmostEqual(w['0.5']['pct'], 100.0, places=3)
            self.assertAlmostEqual(w['1']['pct'], -50.0, places=3)
            self.assertAlmostEqual(w['4']['pct'], 25.0, places=3)
            self.assertAlmostEqual(w['720']['pct'], 150.0, places=3)

    def test_half_an_hour_is_not_measured_against_an_hour_ago(self):
        """A short window strays by a third of itself at most, not the long windows' 45 minutes."""
        with tempfile.TemporaryDirectory() as tmp:
            books = self._books(tmp, [
                (0, {'steel': (1.0, 1.0)}),
                (1, {'steel': (2.0, 2.0)}),     # 30 minutes adrift of the half-hour mark
            ])
            w = c.build_trend(books, NOW)['goods']['steel']['windows']
            self.assertIsNone(w['0.5'])
            self.assertAlmostEqual(w['1']['pct'], -50.0, places=3)

    def test_trend_says_nothing_rather_than_reaching_past_the_tolerance(self):
        """A window with no snapshot near it is unknown, not zero and not the next one along."""
        with tempfile.TemporaryDirectory() as tmp:
            books = self._books(tmp, [
                (0, {'steel': (1.0, 1.0)}),
                (4, {'steel': (2.0, 2.0)}),
                (10, {'steel': (4.0, 4.0)}),   # 2h adrift of the 12h mark, past tolerance
            ])
            w = c.build_trend(books, NOW)['goods']['steel']['windows']
            self.assertAlmostEqual(w['4']['pct'], -50.0, places=3)
            self.assertIsNone(w['12'])
            self.assertIsNone(w['168'])

    def test_a_one_sided_book_has_no_mid_to_compare(self):
        """Half a book is not a price, and inventing one would move the figure on nothing."""
        with tempfile.TemporaryDirectory() as tmp:
            books = self._books(tmp, [
                (0, {'iron': (1.0, 1.0)}),
                (4, {'iron': (2.0, None)}),    # bid only
                (24, {'iron': (None, 3.0)}),   # ask only
            ])
            w = c.build_trend(books, NOW)['goods']['iron']['windows']
            self.assertIsNone(w['4'])
            self.assertIsNone(w['24'])

    def test_commodities_carries_each_good_its_own_trend(self):
        with tempfile.TemporaryDirectory() as tmp:
            books = self._books(tmp, [(0, {'scraps': (0.99, 1.01)}),
                                      (24, {'scraps': (0.49, 0.51)})])
            payload = c.collect(FullClient(), now=NOW)
            built = c.build_commodities(payload, c.build_trend(books, NOW))
            self.assertEqual(built['trend']['measure'], 'mid')
            self.assertNotIn('goods', built['trend'])
            self.assertAlmostEqual(built['commodities']['scraps']['trend']['windows']['24']['pct'],
                                   100.0, places=3)
            self.assertIsNone(built['commodities']['steel']['trend'])

    def test_attribution_names_whoever_is_being_read(self):
        self.assertEqual(c.attribution(c.GATEWAY), 'Supported by warerastats.io')
        self.assertEqual(c.attribution(c.OFFICIAL), 'Read from the official WarEra API')

    def test_changing_base_keeps_the_history_and_credits_the_new_base(self):
        """A base change is not a reason to re-walk the retention window.

        The two bases serve the same sales under the same ids, so the cache stays valid
        across the change. Resetting history_complete would send the scan seven days back,
        which no single run can cover, and the history would never complete again.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            path = tmp / 'market.json'
            on_gateway = c.collect(FullClient(), now=NOW)
            self.assertEqual(on_gateway['source']['base_url'], c.GATEWAY)
            self.assertTrue(all(row['history_complete'] for row in on_gateway['categories'].values()))
            path.write_text(json.dumps(on_gateway), encoding='utf-8')

            class OfficialClient(FullClient):
                base_url = c.OFFICIAL

            # What the run is handed matters more than what it ends with: a fake client
            # reaches the end of history in one page and so completes it again either way.
            handed = {}
            real_collect = c.collect

            def capture(client, previous=None, **kwargs):
                handed.update(previous or {})
                return real_collect(client, previous, **kwargs)

            with patch.dict(os.environ, {'WARERA_API_KEY': 'test-only'}), \
                 patch.object(c, 'Client', lambda *a, **k: OfficialClient()), \
                 patch.object(c, 'collect', capture), \
                 contextlib.redirect_stdout(io.StringIO()) as said:
                self.assertEqual(c.main(['--output', str(path), '--base-url', c.OFFICIAL,
                                         '--public-dir', str(tmp / 'public'),
                                         '--books-dir', str(tmp / 'books'),
                                         '--archive-dir', str(tmp / 'archive')]), 0)
            self.assertIn('the history carries over', said.getvalue())
            self.assertTrue(handed['categories'],
                            'the run was handed no categories to carry over')
            self.assertTrue(all(row['history_complete'] for row in handed['categories'].values()),
                            'the base change threw away the history it should have kept')
            after = json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(after['source']['base_url'], c.OFFICIAL)
            self.assertEqual(after['source']['attribution'], 'Read from the official WarEra API')
            self.assertTrue(all(row['history_complete'] for row in after['categories'].values()))

    def test_missing_key_leaves_existing_file_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'market.json'
            path.write_text('existing data', encoding='utf-8')
            with patch.dict(os.environ, {'WARERA_API_KEY': ''}), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(c.main(['--output', str(path)]), 1)
            self.assertEqual(path.read_text(), 'existing data')

    def test_corrupt_cache_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'market.json'
            path.write_text('{bad', encoding='utf-8')
            with patch.dict(os.environ, {'WARERA_API_KEY': 'test-only'}), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(c.main(['--output', str(path)]), 1)
            self.assertEqual(path.read_text(), '{bad')

    def test_trpc_envelopes_and_embedded_errors(self):
        value = page([])
        self.assertEqual(c.unwrap({'result': {'data': value}}), value)
        self.assertEqual(c.unwrap([{'result': {'data': {'json': value}}}]), value)
        with self.assertRaises(c.ApiError) as error:
            c.unwrap({'error': {'data': {'httpStatus': 401}}})
        self.assertEqual(error.exception.status, 401)

    def test_http_401_does_not_retry_or_expose_key(self):
        client = c.Client(api_key='test-secret-never-log', interval=0)
        error = HTTPError('https://example.invalid', 401, 'Unauthorized', {}, io.BytesIO(b'private response'))
        with patch('collector.build_opener') as opener:
            opener.return_value.open.side_effect = error
            with self.assertRaises(c.ApiError) as raised:
                client.call('transaction.getPaginatedTransactions', {'limit': 100})
            self.assertEqual(opener.return_value.open.call_count, 1)
        self.assertNotIn(client.api_key, str(raised.exception))

    def test_publish_emits_index_summary_and_one_shard_per_item(self):
        with contextlib.redirect_stdout(io.StringIO()):
            output = c.collect(FullClient(), now=NOW)
        with tempfile.TemporaryDirectory() as tmp:
            public, archive = Path(tmp) / 'public', Path(tmp) / 'archive'
            c.publish(output, public, archive, Path(tmp) / 'books', NOW)
            self.assertEqual(len(list((public / 'prices').glob('*.json'))), 36)
            index = json.loads((public / 'index.json').read_text(encoding='utf-8'))
            self.assertEqual(set(index['items']), {row['item_code'] for row in c.categories()})
            summary = json.loads((public / 'summary.json').read_text(encoding='utf-8'))
            # The on-load bundle answers any price without carrying a single sale row.
            self.assertNotIn('sales', json.dumps(summary))
            self.assertTrue(summary['categories']['sniper']['rolls'])
            # Full order books ship separately: a crafting cost must walk the book, but the
            # depth is far too large to carry in the file every visitor loads.
            books = json.loads((public / 'commodities.json').read_text(encoding='utf-8'))
            self.assertEqual(set(books['commodities']), set(c.COMMODITIES))
            self.assertIn('buy_orders', books['commodities']['scraps']['order_book'])
            self.assertNotIn('raw', books['commodities']['scraps']['order_book'])
            self.assertNotIn('order_book', json.dumps(summary))
            shard = json.loads((public / 'prices' / 'sniper.json').read_text(encoding='utf-8'))
            price, sold_at, time_to_sell, roll_index = shard['sales'][0]
            self.assertEqual(price, 50)
            self.assertEqual(time_to_sell, 600)
            self.assertEqual(shard['rolls'][roll_index], {'skills': {'attack': 121, 'criticalChance': 17}})
            self.assertEqual(shard['coverage_start'], sold_at)

    def test_archive_covers_whole_days_only_and_is_written_once(self):
        client, day_before = FullClient(), NOW - timedelta(days=1)
        with contextlib.redirect_stdout(io.StringIO()):
            output = c.collect(client, now=NOW)
        # Backdate one sale into a completed day; today is still accumulating and is skipped.
        rows = output['categories']['sniper']['transactions']
        rows[0]['sold_at'] = c.stamp(day_before)
        with tempfile.TemporaryDirectory() as tmp:
            public, archive = Path(tmp) / 'public', Path(tmp) / 'archive'
            books = Path(tmp) / 'books'
            c.publish(output, public, archive, books, NOW)
            files = sorted(p.name for p in archive.glob('*.json'))
            self.assertEqual(files, [day_before.date().isoformat() + '.json'])
            target = archive / files[0]
            record = json.loads(target.read_text(encoding='utf-8'))
            self.assertEqual(record['sale_count'], 1)
            self.assertEqual(record['sales'][0]['item_code'], 'sniper')
            before = target.stat().st_mtime_ns
            c.publish(output, public, archive, books, NOW)
            self.assertEqual(target.stat().st_mtime_ns, before)

    def test_schema_1_cache_migrates_without_a_refetch(self):
        legacy = {'schema_version': 1, 'categories': {'sniper': {'transactions': [
            dict(self.normalized('legacy'), raw=raw(), equipment={'gone': True},
                 exact_roll={'skills': {'attack': 121}})]}}}
        migrated = c.migrate(legacy)
        row = migrated['categories']['sniper']['transactions'][0]
        self.assertEqual(migrated['schema_version'], c.SCHEMA_VERSION)
        self.assertEqual(set(row), set(c.STORED_FIELDS) - {'stats'})
        self.assertEqual(c.unpack_transaction(row, 'sniper')['unit_price'], 50)
        with self.assertRaises(c.CollectionError):
            c.migrate({'schema_version': 99})

    def test_every_older_schema_migrates_into_a_cache_that_validates(self):
        # The failure this guards against took the collector down for three hours: a change to
        # aggregate() left every existing cache failing validate()'s tamper check, so the
        # collector rejected its own cache on load. Any future change to aggregate() does the
        # same, so the invariant is checked for every version migrate() claims to accept.
        with contextlib.redirect_stdout(io.StringIO()):
            output = c.collect(FullClient(), now=NOW)
        for version in range(1, c.SCHEMA_VERSION):
            aged = json.loads(json.dumps(output))
            aged['schema_version'] = version
            with contextlib.redirect_stdout(io.StringIO()):
                migrated = c.migrate(aged)
            self.assertEqual(migrated['schema_version'], c.SCHEMA_VERSION, f'from schema {version}')
            self.assertEqual(c.validate(migrated, True, NOW), 36, f'from schema {version}')

    def test_a_roll_silent_in_the_comps_window_still_reports_the_retained_one(self):
        # A roll is about one percent of its slot, so most are quiet on any given day. Without
        # the wider window a reader cannot tell "nobody wants this" from "none since Tuesday".
        rows = [self.normalized('recent', hours=1, price=25),
                self.normalized('older', hours=c.COMPS_WINDOW_HOURS + 20, price=20,
                                skills={'attack': 122, 'criticalChance': 17})]
        rolls = c.aggregate(rows, NOW)
        quiet = rolls[c.canonical({'skills': {'attack': 122, 'criticalChance': 17}})]
        self.assertIsNone(quiet['selected']['median'])
        self.assertEqual(quiet['selected']['count'], 0)
        self.assertEqual(quiet['retained_window']['median'], 20)
        self.assertEqual(quiet['retained_window']['count'], 1)
        self.assertEqual(quiet['retained_window_hours'], c.RETENTION_HOURS)
        # and a roll that did trade recently is unaffected
        loud = rolls[c.canonical({'skills': {'attack': 121, 'criticalChance': 17}})]
        self.assertEqual(loud['selected']['median'], 25)

    def test_schema_2_cache_has_its_summaries_rebuilt_not_trusted(self):
        # A cache written before the time-on-market filter carries summaries the current
        # aggregate() would not produce. validate() recomputes them as a tamper check, so
        # unless the migration rebuilds them the collector rejects its own cache on load.
        backlog = self.normalized('backlog', hours=1, price=1,
                                  on_market=timedelta(hours=c.MAX_TIME_ON_MARKET_HOURS + 1))
        fresh = self.normalized('fresh', hours=1, price=25)
        legacy = {'schema_version': 2, 'generated_at': c.stamp(NOW), 'categories': {'sniper': {
            'transactions': [c.pack_transaction(backlog), c.pack_transaction(fresh)],
            'rolls': {'stale-summary-the-old-code-produced': {}}}}}
        migrated = c.migrate(legacy)
        self.assertEqual(migrated['schema_version'], c.SCHEMA_VERSION)
        rolls = migrated['categories']['sniper']['rolls']
        self.assertTrue(c.summaries_match(
            c.aggregate([backlog, fresh], NOW), rolls))
        self.assertEqual(next(iter(rolls.values()))['selected']['count'], 1)
        self.assertEqual(next(iter(rolls.values()))['selected']['median'], 25)


if __name__ == '__main__':
    unittest.main()


class SupplyWeek(unittest.TestCase):
    """A good's supply over the last week, from the points kept a day apart."""
    def test_change_over_the_last_finished_week(self):
        from datetime import date
        s = [{"day": "2026-12-01", "producing": 100, "units": None},
             {"day": "2026-12-02", "producing": 110, "units": 1000.0},
             {"day": "2026-12-09", "producing": 121, "units": 900.0},
             {"day": "2026-12-10", "producing": 5, "units": 5.0}]          # today: still being read
        w = c.supply_week(s, date(2026, 12, 10))
        self.assertEqual(w, {"from": "2026-12-02", "to": "2026-12-09", "producing_pct": 10.0, "units_pct": -10.0})

    def test_nothing_until_a_week_is_kept(self):
        from datetime import date
        s = [{"day": "2026-12-05", "producing": 100}, {"day": "2026-12-09", "producing": 90}]
        self.assertIsNone(c.supply_week(s, date(2026, 12, 10)))
        self.assertIsNone(c.supply_week([{"day": "2026-12-10", "producing": 90}], date(2026, 12, 10)))
        old = [{"day": "2026-12-01", "producing": 100}, {"day": "2026-12-09", "producing": 90}]
        self.assertEqual(c.supply_week(old, date(2026, 12, 10)), {"from": "2026-12-01", "to": "2026-12-09", "producing_pct": -10.0, "units_pct": None})

    def test_a_day_is_the_average_of_its_readings(self):
        p = c.day_point(None, "2026-12-09", 100, None)
        self.assertEqual(p, {"day": "2026-12-09", "producing": 100, "n": 1, "units": None, "nu": 0})
        p = c.day_point(p, "2026-12-09", 90, 400.0)
        p = c.day_point(p, "2026-12-09", 80, 200.0)
        self.assertEqual(p, {"day": "2026-12-09", "producing": 90.0, "n": 3, "units": 300.0, "nu": 2})
        old = c.day_point({"day": "2026-12-08", "producing": 30, "units": 10.0}, "2026-12-08", 10, 30.0)   # kept before averaging: one reading
        self.assertEqual(old, {"day": "2026-12-08", "producing": 20.0, "n": 2, "units": 20.0, "nu": 2})

    def test_the_market_side_of_a_week(self):
        import tempfile
        from datetime import datetime, timezone
        now = datetime(2026, 12, 9, 12, tzinfo=timezone.utc)
        e = datetime(2026, 12, 9, tzinfo=timezone.utc).timestamp()     # today's midnight
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "candles").mkdir()
            bars = [[e - 3600, 0, 0, 0, 0, 10, 22.0, 1],               # yesterday: 2.2 each
                    [e - 7 * 86400 - 3600, 0, 0, 0, 0, 10, 20.0, 1],   # the day a week before: 2.0
                    [e - 3 * 86400, 0, 0, 0, 0, 50, 100.0, 1],
                    [e + 3600, 0, 0, 0, 0, 99, 999.0, 1]]               # today, unfinished: left out
            (Path(d) / "candles" / "steel.json").write_text(json.dumps(
                {"columns": ["t", "open", "high", "low", "close", "quantity", "gold", "trades"], "bars": bars}))
            self.assertEqual(c.supply_market(d, "steel", now), {"market_units_day": round(60 / 7, 1), "price_pct": 10.0})
            self.assertEqual(c.supply_market(d, "iron", now), {})


class SupplyUse(unittest.TestCase):
    """What is used of each good a day, and what the log says went in and out."""
    def test_a_raw_good_is_used_by_what_is_refined_from_it(self):
        from datetime import date
        goods = {"lead": {"units_per_day": 100.0}, "ammo": {"units_per_day": 10.0}, "lightAmmo": {"units_per_day": 20.0},
                 "cocain": {"units_per_day": 50.0}, "steel": {"units_per_day": 9.0}, "coca": {"units_per_day": 5.0}}
        recipes = {"ammo": {"needs": {"lead": 4}}, "lightAmmo": {"needs": {"lead": 1}}, "lead": {"needs": {}}}
        act = {"pills": [{"day": "2026-12-08", "total": 60}, {"day": "2026-12-09", "total": 3}]}
        flow = {"steel": {"day": "2026-12-08", "used": 4}}
        u = c.uses(goods, recipes, act, flow, date(2026, 12, 9))
        self.assertEqual((u["lead"]["units"], u["lead"]["net"], sorted(u["lead"]["into"])), (60.0, 40.0, ["ammo", "lightAmmo"]))
        self.assertEqual((u["cocain"]["units"], u["cocain"]["net"], u["cocain"]["how"]), (60, -10.0, "pills taken"))  # yesterday, not today
        self.assertEqual((u["steel"]["units"], u["steel"]["net"]), (4, None))            # crafts only: no net
        self.assertNotIn("coca", u)

    def test_the_share_of_a_day_that_was_read(self):
        state = {"since": "2026-12-02T06:00:00Z",
                 "gaps": [["dis", "2026-12-03T01:00:00Z", "2026-12-03T03:00:00Z"],
                          ["dis", "2026-12-03T02:00:00Z", "2026-12-03T04:00:00Z"],     # overlaps: counted once
                          ["case1", "2026-12-03T05:00:00Z", "2026-12-03T06:00:00Z"],
                          ["dis", "2026-12-03T23:00:00Z", "2026-12-04T01:00:00Z"]],    # runs over midnight
                 "open": [{"stream": "dis", "stop": "2026-12-04T10:00:00Z", "from": "2026-12-04T12:00:00Z"}]}
        self.assertEqual(c.read_share(state, "dis", "2026-12-01"), 0.0)
        self.assertEqual(c.read_share(state, "dis", "2026-12-02"), 0.75)
        self.assertAlmostEqual(c.read_share(state, "dis", "2026-12-03"), 20 / 24)
        self.assertAlmostEqual(c.read_share(state, "case1", "2026-12-03"), 23 / 24)
        self.assertAlmostEqual(c.read_share(state, "dis", "2026-12-04"), 21 / 24)
        # As the cases scan really leaves them: an open stretch bounded by stream markers.
        state["open"] = [{"stream": "dis", "stop": {"at": "2026-12-04T10:00:00Z", "ids": ["a"]},
                          "from": {"at": "2026-12-04T12:00:00.125Z", "ids": ["b", "c"]},
                          "cursor": "x", "opened": "2026-12-04T13:00:00+00:00"}]
        self.assertAlmostEqual(c.read_share(state, "dis", "2026-12-04"), 21 / 24, places=4)

    def test_flows_scale_a_day_up_for_what_was_not_read(self):
        import gzip, tempfile
        from datetime import date
        with tempfile.TemporaryDirectory() as d:
            store = Path(d) / "cases"; store.mkdir()
            def day(name, dis, craft, c1):
                with gzip.open(store / f"{name}.json.gz", "wt") as f:
                    json.dump({"open": {"case1": {"helmet1": {"": c1}}}, "dis": {"helmet1": [1, dis]}, "craft": {"helmet1": [1, craft]}}, f)
            day("2026-12-01", 100, 300, 10)
            day("2026-12-08", 300, 200, 40)
            day("2026-12-09", 9, 9, 9)                                    # today: left out
            (store / "state.json").write_text(json.dumps({"since": "2026-12-01T00:00:00Z",
                "gaps": [["dis", "2026-12-08T00:00:00Z", "2026-12-08T12:00:00Z"]]}))
            f = c.flows(d, date(2026, 12, 9))
        self.assertEqual([p["day"] for p in f["daily"]], ["2026-12-01", "2026-12-08"])
        self.assertEqual(f["daily"][1]["scraps_in"], 600)                # half the day read: doubled
        self.assertEqual(f["scraps"], {"day": "2026-12-08", "made": 600, "used": 200, "net": 400, "made_pct": 500.0,
                                       "used_pct": -33.3, "week_net": 400, "week_days": 1, "read": 0.5})
        self.assertEqual((f["case1"]["used"], f["case1"]["used_pct"]), (40, 300.0))

    def test_kept_by_buyers_nets_out_flips_over_the_week(self):
        import gzip, tempfile
        from datetime import date
        cols = ["item", "unit_price", "second_of_day", "quantity", "seconds_on_market", "seller", "buyer", "id", "seller_for", "buyer_for"]
        def day(store, name, sales):
            with gzip.open(store / f"{name}.json.gz", "wt") as f:
                json.dump({"columns": cols, "items": ["iron"], "users": ["maker", "flip", "user", "state"], "sales": sales}, f)
        with tempfile.TemporaryDirectory() as d:
            store = Path(d) / "trades"; store.mkdir()
            day(store, "2026-12-07", [[0, 1.0, 10, 100, 1, 0, 1, "a", None, None],      # maker -> flipper 100
                                      [0, 1.0, 20, 50, 1, 0, 2, "b", None, None]])      # maker -> user 50
            day(store, "2026-12-08", [[0, 1.0, 10, 80, 1, 1, 2, "c", None, None],       # flipper -> user 80 (kept 20)
                                      [0, 1.0, 20, 70, 1, 0, 3, "d", None, "c:xx"]])    # maker -> a country 70
            day(store, "2026-12-09", [[0, 1.0, 10, 999, 1, 0, 2, "e", None, None]])     # today: left out
            k = c.kept_by_buyers(d, date(2026, 12, 9))
        self.assertEqual(k["iron"], {"traded": 150.0, "kept": 75.0, "flipped": 40.0, "groups_pct": 23.3, "days": 2, "to": "2026-12-08"})
        # user kept 130, flipper 20 = 150 over 2 days; flipper bought 100 and sold 80: 80 flipped

    def test_activity_is_read_at_most_once_an_hour(self):
        from datetime import datetime, timedelta, timezone
        now = datetime(2026, 12, 9, 12, tzinfo=timezone.utc)
        calls = []
        got = {"damage": [{"day": "2026-12-08", "total": 5.0}], "pills": []}
        a = c.activity(None, now, fetch=lambda: calls.append(1) or dict(got))
        self.assertEqual(a["damage"], got["damage"])
        self.assertIs(c.activity({"activity": a}, now + timedelta(minutes=30), fetch=lambda: calls.append(1) or got), a)
        self.assertEqual(c.activity({"activity": a}, now + timedelta(minutes=90), fetch=lambda: calls.append(1)), a)   # failed: kept
        self.assertEqual(len(calls), 2)


class Recipes(unittest.TestCase):
    def test_read_once_a_day_and_kept(self):
        import tempfile
        from datetime import datetime, timedelta, timezone
        now = datetime(2026, 12, 9, 12, tzinfo=timezone.utc)
        cfg = {"items": {"lead": {"type": "raw", "productionPoints": 1}, "ammo": {"type": "product", "productionPoints": 4, "productionNeeds": {"lead": 4}},
                         "case1": {"type": "case"}, "jet": {"type": "weapon", "productionPoints": None}}}
        calls = []
        with tempfile.TemporaryDirectory() as d:
            got = c.game_recipes(lambda p, q: calls.append(p) or cfg, d, now)
            self.assertEqual(got, {"lead": {"type": "raw", "points": 1.0, "needs": {}}, "ammo": {"type": "product", "points": 4.0, "needs": {"lead": 4.0}}})
            self.assertEqual(c.game_recipes(lambda p, q: calls.append(p) or cfg, d, now + timedelta(hours=5)), got)
            self.assertEqual(len(calls), 1)
            self.assertEqual(c.game_recipes(lambda p, q: 1 / 0, d, now + timedelta(hours=30)), got)   # fails: the kept copy
