"""Read-only WarEra Case I market collector. Python 3.11+, standard library only."""
from __future__ import annotations

import argparse
import bisect
import copy
import gzip
import json
import math
import os
import statistics
import sys
import tempfile
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

import alliances
import cases
import reach
import resting
import thin
import crafters
import daily
import fighting
import levels
import pnl
import traders
import updates
import valuation

ROOT = Path(__file__).resolve().parent
GATEWAY = "https://gateway.warerastats.io/trpc"
OFFICIAL = "https://api2.warera.io/trpc"
# Reads go to the official API. The Gateway served this collector from the start and still
# answers for books, prices and names, but from 2026-10-16 16:00 it began answering HTTP
# 500 to every transaction.getPaginatedTransactions, in every shape and at every page size,
# which is the one procedure behind both the equipment scan and the commodity fills. The
# official base answers all four calls the collector makes, and - measured over sixty-five
# sales held on both sides - hands back the same transaction ids carrying the same money,
# quantity and timestamp, so the cache dedupes across the change rather than double-counting
# it. Pass --base-url to go back once the Gateway is serving transactions again.
DEFAULT_BASE_URL = OFFICIAL
# Every code itemTrading.getPrices returns. The call is already made unfiltered on every
# run; until now all but three of its rows were discarded. The game sends bare numbers with
# no display name, so the names are ours and have to be kept by hand - a new item appears as
# its code until it is added here, which is visible rather than silent.
COMMODITIES = {
    "ammo": "Ammo", "bread": "Bread", "case1": "Case I", "case2": "Case II",
    "coca": "Coca", "cocain": "Cocain", "concrete": "Concrete", "cookedFish": "Cooked Fish",
    "fish": "Fish", "grain": "Grain", "heavyAmmo": "Heavy Ammo", "iron": "Iron",
    "lead": "Lead", "lightAmmo": "Light Ammo", "limestone": "Limestone",
    "livestock": "Livestock", "oil": "Oil", "paper": "Paper", "petroleum": "Petroleum",
    "scraps": "Scrap", "steak": "Steak", "steel": "Steel", "wood": "Wood",
    "woodenCase": "Wooden Case",
}

# A commodity's own sales, for candles. The equipment scan reads the shared itemMarket
# stream and distributes by code, which cannot be reused here: a census of 600 stream rows
# found 600 equipment rows and no commodities, so commodity fills do not ride it. They come
# from a per-item query instead, one call each.
#
# That query is filtered by item, not by transaction type, so it returns whatever else
# happened to the item. Only a market sale has a price, and only market sales may reach a
# price series - see commodity_sale().
#
# A commodity sale is "trading", not the "itemMarket" the equipment stream uses. The two
# halves of the market are different transaction types and the difference is not cosmetic:
# a filter written for equipment keeps nothing here. Measured on 100 rows an item, steel
# came back 100 trading, case1 mostly trading, and scraps 72 dismantleItem, 26 craftItem
# and 2 trading - so on a scrap-like item most of a page is other people's crafting, and
# the pages have to be asked for by type or almost nothing survives the filter.
# The three the calculator actually reads: it prices a craft off scraps and steel, and a
# case off case1. Those failing is a fault worth a red run. The other twenty are collected
# because a chart wants them, and one of them missing a book on a transient network error is
# not a reason to call the run bad - with three commodities that almost never happened, with
# twenty-three it happens most runs, and a health signal that cries every run stops being
# read. They are still reported; they just do not condemn the run.
REQUIRED_COMMODITIES = ("case1", "scraps", "steel")

# What a request is given before it is called dead. Callers working inside a slice of the
# run pass less; see COMMODITY_TRADE_TIMEOUT_SECONDS.
REQUEST_TIMEOUT_SECONDS = 30

COMMODITY_TRADE_TYPE = "trading"
# A hundred rows an item was what the thin goods died on. The query asks the API for one
# item's trading rows, and a busy item fills a hundred of them out of recent history while
# a quiet one makes the server walk the whole week to find that many - so oil, paper, wood,
# ammo, coca, fish, lead and livestock timed out at thirty seconds on every single run, and
# the market page drew their silence as a quiet market rather than a missing one.
#
# Twenty-five rows a page over eight pages keeps the same two hundred row ceiling, which is
# what a fifteen minute gap needs on the busiest item, while each request asks for little
# enough to come back. The incremental stop still ends a healthy item after a page or two.
COMMODITY_TRADE_LIMIT = 25
COMMODITY_TRADE_PAGES = 8
# And when one still does not come back, it should cost the slice a fraction of what it did.
# A failed call aborts its item, so the bill for a dead item is attempts times this rather
# than the thirty second default: twenty-five seconds instead of seventy, which is the
# difference between five bad items eating the whole pass and leaving most of it intact.
COMMODITY_TRADE_TIMEOUT_SECONDS = 10

# What the trade pass may spend. A cold cache wants several pages an item across
# twenty-three items, and on the first run that arithmetic spent the whole budget before the
# equipment scan had started: 39 requests, nothing collected, all thirty-six categories
# failed. Moving it after the scan fixed the starvation but not the length - the run still
# took a quarter of an hour, which is longer than the interval it is scheduled on, so runs
# began stacking behind each other.
#
# The reason is latency rather than volume: those 39 requests took 600 seconds, about
# fifteen seconds each, because a per-item transaction query is not something the Gateway
# serves from cache. So the pass gets a fixed slice of wall clock rather than a page count,
# and visits the items that waited longest first. Coverage comes round over several runs,
# which is what an incremental collector is for, and a run stays short enough that the next
# one starts on time.
COMMODITY_TRADE_ATTEMPTS = 2
# A name is cheap - user.getUserLite answers in well under a second, unlike the per-item
# transaction query - but there are thousands of accounts and no procedure takes a list, so
# they are resolved a slice at a time, busiest first, and kept.
USER_NAME_BUDGET_SECONDS = 45
USER_NAME_REFRESH_DAYS = 14
# Names of accounts no longer trading would otherwise never be asked again: a renamed or
# deleted (anonymised) account kept its old name for good. A few dozen of the longest-unchecked
# are re-read each run, so every name is at most a few days past its refresh window.
USER_NAME_SWEEP = 50
USER_NAME_SWEEP_SECONDS = 30
# Fighters (battle loot, gear worn out) who never trade are not in the ranking above, so their
# country stays unknown and fighting.json counts them under "none". After the traders, a few of
# them per run, busiest first; at the hourly schedule that names a few hundred a day.
FIGHTER_NAMES_PER_RUN = 30
FIGHTER_NAMES_SECONDS = 15
# An order priced far away from the item is not a position, it is a placeholder. One unit of
# fish at 999999 outweighed every real order in the game when weighted by notional.
OFF_MARKET_BAND = 2.0
# The slice was 150 seconds against a 600 second run, and the run finishes in 255: the
# trade pass was rationed against time nothing else was spending. Three items a turn over
# twenty-four items is a two hour rotation, so a page reading "updated 5 minutes ago" was
# drawing hour-old velocity, and a chronically failing item pushed that to days. Taking the
# idle 180 seconds puts the run near 435 of its 600, still inside the job's fourteen
# minutes, and turns the rotation over in well under an hour.
COMMODITY_TRADE_BUDGET_SECONDS = 330
COMMODITY_TRADE_RESERVE_SECONDS = 90
SCHEMA_VERSION = 7

# How much of the captured book history is served, and how deep. Three days answers the
# questions a single snapshot cannot - whether the wall under the price is building or
# eroding, how long the touch has held, whether a level has held before - and the top rungs
# are where those answers live. A snapshot of three commodities is about 140 bytes, so the
# window is roughly 45 KB: small enough to hand a phone whole.
BOOK_HISTORY_HOURS = 72
# What a trader asks of a price first: which way, and by how much, over the spans a
# position is actually held for - from the last half hour (is it moving right now?) to the
# last month. The windows read the book captures on disk, which go back months, not the
# fills, so thirty days is as cheap to answer as seven.
TREND_WINDOWS_HOURS = (0.5, 1, 4, 12, 24, 48, 168, 720)
# Snapshots land about every fifteen minutes, so three of them is enough slack to survive
# a missed run without silently comparing against the wrong hour. A short window cannot
# afford that much: half an hour measured against a snapshot 75 minutes old is not half an
# hour. Each window may stray by a third of itself, between ten minutes and this ceiling.
TREND_TOLERANCE_MINUTES = 45


def trend_key(hours):
    """The window's name in the published JSON: '0.5', '1', '720'."""
    return "%g" % hours


def trend_tolerance(hours):
    return timedelta(minutes=min(TREND_TOLERANCE_MINUTES, max(10, hours * 20)))
BOOK_HISTORY_RUNGS = 6

# Whether an item's roll prices it. A roll is worth something when the spread between what
# different rolls fetch is large against the noise inside one roll, and worth nothing when
# it is not - and the two cases want opposite advice, so the measure has to be published
# rather than assumed. Measured across this cache the split is not close: sniper 28.6,
# helmet3 18.3, rifle 17.3, tank 13.8 on one side; knife 1.7, every tier-1 and tier-2 piece
# between 0.5 and 1.5, and the gun at 0.0 - one price, 4.000, across twelve thousand sales.
# Nothing lands between 1.7 and 4.7, so the threshold sits in the gap.
FLAT_RATIO = 3.0
SHAPE_MIN_ROLL_SALES = 8
SHAPE_MIN_ROLLS = 4
SHAPE_MIN_SALES = 60

# How long retained transactions live in the rolling output. The source only exposes a short
# rolling window, so depth accumulates forward: a fresh cache reaches RETENTION_HOURS only
# after running for that long. Distinct from COMPS_WINDOW_HOURS below.
RETENTION_HOURS = 168
# The price-comparison windows. These size the published roll statistics and are deliberately
# narrower than retention: stale sales make poor comparables, but the retained rows remain
# available to consumers that want to widen the window themselves.
COMPS_WINDOW_HOURS = 48
PRIMARY_HOURS = 24
# Both windows above filter on when a sale CLOSED. That is not enough on its own: a listing
# created months ago clears today and lands inside the 24h window carrying the price it was
# posted at. When the game moved its legal price brackets on 2026-08-29, three months of
# knife listings pinned at 1.80 kept clearing against a market whose fresh listings were
# selling at 2.50, and the published median tracked the backlog rather than the market. A
# sale that sat this long was priced under conditions that no longer hold, so it is not a
# comparable. Raw sale rows keep everything; only the statistics apply this.
MAX_TIME_ON_MARKET_HOURS = COMPS_WINDOW_HOURS
# Every incremental run re-reads this far past its checkpoint to catch delayed ingestion.
# The upstream gateway scrapes every 5 seconds, so this is ~350x the expected delay;
# full_rescan_interval_hours is the real backstop.
OVERLAP_HOURS = 0.5
FULL_RESCAN_HOURS = 6
# How deep the periodic backstop re-reads. It exists to recover records that arrived late
# and the overlap missed, not to rebuild the cache: the retained week accumulates forward
# and re-paging it costs about 62 pages per hour of history, so the full window is several
# thousand pages and cannot complete in one run. Six times the incremental overlap is far
# beyond the upstream scrape delay of five seconds.
BACKSTOP_HOURS = 3
# How deep a cache with no history of its own tries to go on its first run. Paging the whole
# retention window in one go cannot be done inside the page budget - the shared stream runs
# about eleven pages an hour, so 168h is roughly 1,800 pages against a limit of 1,000 - and a
# fresh cache that tries it exhausts the budget, errors, keeps last_success_at unset, fails
# --require-healthy, and does the same again on the next run for ever. Depth is meant to
# accumulate forward anyway, so the first run takes a bite it can finish and the window grows
# from there.
INITIAL_DEPTH_HOURS = 48
RECENCY_HALF_LIFE_HOURS = 12
MIN_PRIMARY_COMPS = 3

# Fields taken straight from the API. Everything else on a record is recomputed from these by
# derive_transaction(), so the rolling cache stores only these and rehydrates on read: a
# derived field that is never written can never drift from the values it came from.
PRIMITIVE_FIELDS = ("id", "item_code", "sold_at", "seller_id", "buyer_id", "offer_created_at",
                    "money", "quantity", "skills", "stats", "state", "max_state")
# item_code is omitted on disk because a record already lives under its category's key.
STORED_FIELDS = tuple(field for field in PRIMITIVE_FIELDS if field != "item_code")


class CollectionError(Exception):
    pass


class ApiError(CollectionError):
    def __init__(self, message, status=None, retry_after=0):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def utcnow():
    return datetime.now(timezone.utc)


def stamp(value):
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_time(value):
    if not isinstance(value, str):
        raise CollectionError("Missing or invalid timestamp")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise CollectionError("Invalid ISO timestamp") from exc
    if result.tzinfo is None:
        raise CollectionError("Timestamp has no timezone")
    return result.astimezone(timezone.utc)


def number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) else None


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def categories():
    rows = json.loads((ROOT / "config/case1_items.json").read_text(encoding="utf-8"))
    codes = [row["item_code"] for row in rows]
    expected = {"knife", "gun", "rifle", "sniper", "tank", "jet"}
    expected.update(f"{slot}{tier}" for slot in ("boots", "helmet", "gloves", "chest", "pants") for tier in range(1, 7))
    if len(codes) != 36 or set(codes) != expected:
        raise CollectionError("Case I manifest must contain exactly the 36 expected categories")
    return rows


def unwrap(body):
    if isinstance(body, list) and len(body) == 1:
        body = body[0]
    if not isinstance(body, dict):
        raise ApiError("Invalid tRPC response envelope")
    if "error" in body:
        error = body["error"]
        error = error.get("json", error) if isinstance(error, dict) else {}
        details = error.get("data", {})
        status = details.get("httpStatus") if isinstance(details, dict) else None
        raise ApiError(f"tRPC request failed (HTTP {status or 'unknown'})", status)
    try:
        payload = body["result"]["data"]
    except (KeyError, TypeError) as exc:
        raise ApiError("Missing result.data in tRPC response") from exc
    if isinstance(payload, dict) and "json" in payload and set(payload) <= {"json", "meta"}:
        payload = payload["json"]
    return payload


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ApiError("API redirect refused to protect the API key", code)


def retry_delay(header):
    try:
        return max(0, float(header))
    except (TypeError, ValueError):
        try:
            return max(0, (parsedate_to_datetime(header) - utcnow()).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return 0


def attribution(base_url):
    """Who to credit for the data, which is whoever is actually being read."""
    return ("Supported by warerastats.io" if base_url == GATEWAY
            else "Read from the official WarEra API")


class Client:
    """One shared rate limiter for workers and retries; never logs the API key."""
    def __init__(self, base_url=DEFAULT_BASE_URL, api_key=None, interval=0.5, max_seconds=600):
        if base_url not in (GATEWAY, OFFICIAL):
            raise CollectionError("Only the official API and WarEraStats Gateway are supported")
        self.base_url = base_url
        self.api_key = api_key
        self.interval = interval
        self.deadline = time.monotonic() + max_seconds
        self.lock = threading.Lock()
        self.next_request = 0.0
        self.cooldown_until = 0.0
        self.requests = 0

    def _throttle(self):
        while True:
            with self.lock:
                now = time.monotonic()
                target = max(self.next_request, self.cooldown_until, now)
                if target >= self.deadline:
                    raise ApiError("Run time budget reached; retry on the next scheduled run")
                delay = target - now
                if delay <= 0:
                    self.next_request = now + self.interval
                    self.requests += 1
                    return
            time.sleep(min(delay, 1))

    def call(self, procedure, params=None, attempts=4, timeout=REQUEST_TIMEOUT_SECONDS):
        """attempts is how many times a retryable failure is worth paying for.

        The default suits the equipment scan, where a lost page is a hole in the history.
        A caller working inside a slice of the run passes fewer: four tries at a thirty
        second timeout plus backoff is over two minutes spent on one item, which is the
        whole slice, and the items behind it get nothing.
        """
        url = self.base_url + "/" + procedure + "?" + urlencode({"input": canonical(params or {})})
        headers = {"Accept": "application/json", "User-Agent": f"warera-case1-collector/1.0 ({attribution(self.base_url)})"}
        if self.api_key:
            headers["X-API-Key"] = self.api_key
        for attempt in range(attempts):
            self._throttle()
            try:
                remaining = self.deadline - time.monotonic()
                with build_opener(NoRedirect()).open(Request(url, headers=headers), timeout=max(0.1, min(timeout, remaining))) as response:
                    return unwrap(json.load(response))
            except HTTPError as exc:
                reason = " (valid WARERA_API_KEY required)" if exc.code in (401, 403) else ""
                failure = ApiError(f"{procedure}: HTTP {exc.code}{reason}", exc.code, retry_delay(exc.headers.get("Retry-After")))
                exc.close()
            except ApiError as exc:
                failure = exc
            except (URLError, TimeoutError, OSError) as exc:
                failure = ApiError(f"{procedure}: network request failed ({type(exc).__name__})", 503)
            except (ValueError, TypeError) as exc:
                raise ApiError(f"{procedure}: invalid JSON response") from exc
            if failure.status not in (408, 429, 500, 502, 503, 504) or attempt == attempts - 1:
                raise failure
            delay = max(2 ** attempt, failure.retry_after)
            with self.lock:
                self.cooldown_until = max(self.cooldown_until, time.monotonic() + delay)
        raise AssertionError("Unreachable retry state")


def roll_of(transaction):
    """Rebuild the exact roll from a record. roll_key is its canonical JSON form."""
    fields = ((key, transaction.get(key)) for key in ("skills", "stats"))
    return {key: value for key, value in fields if isinstance(value, dict) and value}


def derive_transaction(base):
    """Recompute every derived field from the primitive fields of a record.

    Both normalize_transaction() and validate() go through this, so a stored record can be
    re-derived and checked without retaining a copy of the original API payload.
    """
    exact_roll = roll_of(base)
    numeric_roll = bool(exact_roll) and all(number(v) is not None for fields in exact_roll.values() for v in fields.values())
    state = number(base.get("state"))
    max_state = number(base.get("max_state"))
    full_condition = state is not None and max_state is not None and max_state > 0 and state == max_state
    ratio = state / max_state if state is not None and max_state is not None and max_state > 0 else None
    money = number(base.get("money"))
    quantity = number(base.get("quantity"))
    unit_price = money / quantity if money is not None and quantity is not None and quantity > 0 else None
    issues = []
    if not numeric_roll:
        issues.append("missing_or_invalid_exact_roll")
    if ratio is None or not 0 <= ratio <= 1:
        issues.append("missing_or_invalid_condition")
    if unit_price is None or unit_price <= 0:
        issues.append("missing_or_invalid_price")
    if quantity != 1:
        issues.append("non_single_equipment_quantity")
    offer_time = base.get("offer_created_at")
    time_to_sell = None
    if offer_time is not None:
        try:
            time_to_sell = (parse_time(base["sold_at"]) - parse_time(offer_time)).total_seconds()
            if time_to_sell < 0:
                time_to_sell = None
                issues.append("offer_after_sale")
        except CollectionError:
            issues.append("invalid_offer_timestamp")
    return {
        **{key: copy.deepcopy(base.get(key)) for key in PRIMITIVE_FIELDS},
        "time_to_sell_seconds": time_to_sell, "unit_price": unit_price,
        "condition_ratio": ratio, "full_condition": full_condition,
        "roll_key": canonical(exact_roll) if numeric_roll else None,
        "eligible_for_comps": full_condition and numeric_roll and unit_price is not None and unit_price > 0 and quantity == 1,
        "quality_issues": issues,
    }


def pack_transaction(transaction):
    """Project a record down to what is written to disk. Absent values are omitted."""
    return {field: transaction[field] for field in STORED_FIELDS if transaction.get(field) is not None}


def unpack_transaction(row, item_code):
    if not isinstance(row, dict):
        raise CollectionError("Stored transaction is not an object")
    return derive_transaction({**row, "item_code": item_code})


def normalize_transaction(raw, item_code):
    if not isinstance(raw, dict):
        raise CollectionError("Transaction is not an object")
    txid = raw.get("_id", raw.get("id"))
    if not isinstance(txid, str) or not txid:
        raise CollectionError("Transaction has no stable ID")
    if raw.get("transactionType") != "itemMarket" or raw.get("itemCode") != item_code:
        raise CollectionError("Transaction filter mismatch; refusing cross-category data")
    sold = parse_time(raw.get("createdAt"))
    equipment = raw.get("item")
    equipment = equipment if isinstance(equipment, dict) else {}
    code = equipment.get("code", equipment.get("itemCode"))
    if code is not None and code != item_code:
        raise CollectionError("Equipment code does not match its transaction")
    # The original payload and the full equipment object are deliberately not retained: every
    # field either survives below or is recomputed by derive_transaction() from what does.
    return derive_transaction({
        "id": txid, "item_code": item_code, "sold_at": stamp(sold),
        "seller_id": raw.get("sellerId"), "buyer_id": raw.get("buyerId"),
        "offer_created_at": raw.get("offerCreatedAt"),
        "money": number(raw.get("money")),
        "quantity": number(raw.get("quantity", equipment.get("quantity", 1))),
        "skills": equipment.get("skills"), "stats": equipment.get("stats"),
        "state": number(equipment.get("state")),
        "max_state": number(equipment.get("maxState", equipment.get("max_state"))),
    })


def page_data(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise CollectionError("Transaction page must have an items array")
    if "nextCursor" not in payload:
        raise CollectionError("Transaction page has no pagination metadata")
    cursor = payload["nextCursor"]
    if cursor is not None and not isinstance(cursor, str):
        raise CollectionError("Invalid nextCursor")
    if payload.get("hasMore") and not cursor:
        raise CollectionError("Page claims more records but has no cursor")
    if not payload["items"] and cursor:
        raise CollectionError("Empty page with a cursor; coverage cannot be trusted")
    return payload["items"], cursor


def collect_market(client, manifest, previous, now, max_pages=1000):
    """Scan itemMarket once, then distribute exact records across Case I codes."""
    cutoff = now - timedelta(hours=RETENTION_HOURS)
    codes = [cat["item_code"] for cat in manifest]
    old = {code: previous.get(code, {}) for code in codes}
    kept = {code: {row["id"]: unpack_transaction(row, code) for row in old[code].get("transactions", [])
                   if cutoff <= parse_time(row["sold_at"]) <= now} for code in codes}
    known = {txid for rows in kept.values() for txid in rows}
    checkpoints = [row.get("last_success_at") for row in old.values()]
    checkpoint = min(checkpoints, key=parse_time) if all(checkpoints) else None
    # A cache that has never reached the boundary has to page all the way there. A cache
    # that already has must not: re-reading the whole retention window every six hours is
    # what made the scan unable to finish inside any sane time budget.
    never_complete = any(not row.get("history_complete") for row in old.values())
    periodic = any(not row.get("last_full_scan_at")
                   or parse_time(row["last_full_scan_at"]) <= now - timedelta(hours=FULL_RESCAN_HOURS)
                   for row in old.values())
    full_scan = never_complete or periodic
    initial = never_complete and checkpoint is None
    deep_floor = (max(cutoff, now - timedelta(hours=INITIAL_DEPTH_HOURS)) if initial
                  else cutoff if never_complete
                  else max(cutoff, now - timedelta(hours=BACKSTOP_HOURS)))
    overlap_cutoff = max(cutoff, parse_time(checkpoint) - timedelta(hours=OVERLAP_HOURS)) if checkpoint else cutoff
    # The backstop is a ceiling on work, never a reason to skip history. Stopping three hours
    # back while the last success is four hours back leaves that hour unfetched, and the
    # checkpoint then moves past it, so the sales in the gap are gone from the cache and the
    # archive alike. Whichever floor is older wins.
    if checkpoint and not never_complete:
        deep_floor = min(deep_floor, overlap_cutoff)
    complete_stops = ("retention_boundary", "end_of_history",
                      f"initial_depth_{INITIAL_DEPTH_HOURS:g}h")
    cursor = None
    seen_cursors = set()
    pages = 0
    stop = None
    error = None
    reached_known = False
    try:
        for _ in range(max_pages):
            params = {"transactionType": "itemMarket", "limit": 100}
            if cursor:
                params["cursor"] = cursor
            raw_rows, next_cursor = page_data(client.call("transaction.getPaginatedTransactions", params))
            pages += 1
            if any(not isinstance(raw, dict) or raw.get("transactionType") != "itemMarket" for raw in raw_rows):
                raise CollectionError("Market stream returned a different transaction type")
            dates = [parse_time(raw.get("createdAt")) for raw in raw_rows]
            if any(date > now + timedelta(minutes=5) for date in dates):
                raise CollectionError("Transaction timestamp too far in the future")
            for raw, date in zip(raw_rows, dates):
                code = raw.get("itemCode")
                if not isinstance(code, str) or not code:
                    raise CollectionError("Market transaction has no item code")
                if code not in kept:
                    continue
                row = normalize_transaction(raw, code)
                reached_known = reached_known or row["id"] in known
                if cutoff <= date <= now:
                    kept[code][row["id"]] = row
            oldest = min(dates) if dates else None
            if pages % 10 == 0:
                print(f"Market history: {pages} pages, {sum(map(len, kept.values()))} Case I sales retained", flush=True)
            # Gateway sorts by whole seconds. Walk past the boundary second.
            if oldest is not None and oldest < cutoff - timedelta(seconds=1):
                stop = "retention_boundary"
            elif not next_cursor:
                stop = "end_of_history"
            elif full_scan and oldest is not None and oldest < deep_floor - timedelta(seconds=1):
                stop = (f"initial_depth_{INITIAL_DEPTH_HOURS:g}h" if initial
                        else f"backstop_{BACKSTOP_HOURS:g}h")
            elif not full_scan and reached_known and oldest is not None and oldest < overlap_cutoff - timedelta(seconds=1):
                stop = f"known_history_with_{OVERLAP_HOURS:g}h_overlap"
            if stop:
                break
            if next_cursor in seen_cursors:
                raise CollectionError("Repeated pagination cursor")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        if not stop:
            raise CollectionError(f"Reached {max_pages} pages before covering the history window")
    except CollectionError as exc:
        error = str(exc)
    results = {}
    for category in manifest:
        code = category["item_code"]
        rows = sorted(kept[code].values(), key=lambda tx: (tx["sold_at"], tx["id"]), reverse=True)
        result = {
            **category, "status": "error" if error else "ok", "error": error,
            "attempted_at": stamp(now), "last_success_at": old[code].get("last_success_at") if error else stamp(now),
            "last_full_scan_at": old[code].get("last_full_scan_at") if error or not full_scan else stamp(now),
            # Reaching the depth this run set out to reach is what completes the history,
            # whether that was the retention boundary or the first run's initial bite.
            "history_complete": bool(old[code].get("history_complete"))
                                if error or stop not in complete_stops else True,
            "pages_fetched": pages, "stop_reason": stop, "full_scan": full_scan,
            "new_transaction_count": len(set(kept[code]) - known), "transaction_count": len(rows),
            "quality_issue_count": sum(bool(tx["quality_issues"]) for tx in rows),
            "transactions": [pack_transaction(tx) for tx in rows],
        }
        result["rolls"] = aggregate(rows, now)
        result["price_shape"] = price_shape(rows, now)
        results[code] = result
    if error:
        print(f"Market history incomplete: {error}", flush=True)
    return results


def quantiles(values, steps=20):
    """steps+1 points from the minimum to the maximum, so a consumer can place any price in
    the distribution by interpolating rather than by carrying every sale."""
    ordered = sorted(values)
    if not ordered:
        return []
    last = len(ordered) - 1
    out = []
    for i in range(steps + 1):
        pos = last * i / steps
        low = int(pos)
        high = min(last, low + 1)
        out.append(round(ordered[low] + (ordered[high] - ordered[low]) * (pos - low), 6))
    return out


def price_shape(transactions, now):
    """Does this item's roll price it, and what does the item as a whole fetch?

    The calculator prices a piece off its own exact roll, which is right where a roll is
    worth something and quietly wrong where it is not. On a knife the medians run 1.756 at
    attack 25 and 1.810 at 36 - flat, inside the noise of a single roll - and then 1.899,
    2.200 and 3.000 at 38, 39 and 40. Pricing the flat part off thirty-five sales of one
    roll is fitting noise, and it produced one price for every knife in a hand: too high for
    the twenty that do not sell and too low for the one that would.

    So the shape is measured and published, and the advice can differ. `flat` says the roll
    is not the thing to price against; `quantiles` is what the item itself fetches, which is
    what a consumer should place an asking price against instead."""
    rows = [tx for tx in transactions
            if tx["eligible_for_comps"]
            and now - timedelta(hours=RETENTION_HOURS) <= parse_time(tx["sold_at"]) <= now
            and not stale_listing(tx)]
    if len(rows) < SHAPE_MIN_SALES:
        return None
    groups = defaultdict(list)
    for tx in rows:
        groups[tx["roll_key"]].append(tx["unit_price"])
    medians, spreads = [], []
    for prices in groups.values():
        if len(prices) < SHAPE_MIN_ROLL_SALES:
            continue
        ordered = sorted(prices)
        medians.append(statistics.median(ordered))
        low = ordered[int(len(ordered) * 0.25)]
        high = ordered[int(len(ordered) * 0.75)]
        if low > 0:
            spreads.append((high / low - 1) * 100)
    if len(medians) < SHAPE_MIN_ROLLS or not spreads:
        return None
    medians.sort()
    lo = medians[int(len(medians) * 0.1)]
    hi = medians[int(len(medians) * 0.9)]
    between = (hi / lo - 1) * 100 if lo > 0 else 0.0
    within = statistics.median(spreads)
    ratio = between / max(1.0, within)
    prices = [tx["unit_price"] for tx in rows]

    # A flat item is not uniformly flat. A knife is a commodity at 1.75 across every roll
    # from 21 to 37 attack and then 4.08 at 40 attack with 5 crit, and those top rolls are
    # a tenth of the sales and the whole top half of the item's distribution. Placing a
    # commodity ask against that mixture flatters it: 1.85 reads as the middle of the item
    # and is high against the rolls it actually competes with.
    #
    # So the band an ordinary roll competes in is published separately, with the rolls that
    # fetch a premium taken out. Twice, because the first cut is made against a median the
    # premium rolls are themselves inflating.

    margin = 1 + max(0.10, within / 100)
    base = prices
    cut = 0.0
    for _ in range(2):
        cut = statistics.median(base) * margin
        keep = [key for key, group in groups.items()
                if len(group) < SHAPE_MIN_ROLL_SALES or statistics.median(group) <= cut]
        picked = [price for key in keep for price in groups[key]]
        if len(picked) < SHAPE_MIN_SALES:
            break
        base = picked
    return {"sales": len(rows), "rolls_measured": len(medians),
            "roll_spread_pct": round(between, 2), "within_roll_pct": round(within, 2),
            "ratio": round(ratio, 2), "flat": ratio < FLAT_RATIO,
            "premium_above": round(cut, 6), "base_sales": len(base),
            "quantiles": quantiles(prices), "base_quantiles": quantiles(base)}


def summarize(rows, now, timed=None):
    """`rows` price the roll; `timed` times it, and the two are not the same set.

    A sale off a listing that sat longer than the comps window is a poor comparable, so it
    is kept out of the price. Keeping it out of the time to sell as well was a mistake in
    one direction only: the filter drops slow sales and nothing else, so every roll it
    touched came out looking quicker than it is. On this cache it touched 298 of 1,072
    priced rolls, and the uncensored median was higher on all 298 of them - it cannot be
    otherwise. Forty rolls more than doubled, and the knife at attack 24, crit 5 published
    1.1 minutes against a true 2.6 days, which is the roll nobody wants reading as the
    fastest thing on the board.

    So the price keeps its filter and the clock does not."""
    timed = rows if timed is None else timed
    if not rows:
        return {"count": 0, "median": None, "recency_weighted_price": None, "weighted_median": None,
                "min": None, "max": None, "median_time_to_sell_seconds": None, "stale_excluded": 0}
    prices = [row["unit_price"] for row in rows]
    half_life = RECENCY_HALF_LIFE_HOURS * 3600
    weights = [2 ** (-max(0, (now - parse_time(row["sold_at"])).total_seconds()) / half_life) for row in rows]
    halfway = sum(weights) / 2
    cumulative = 0.0
    weighted_median = None
    for price, weight in sorted(zip(prices, weights)):
        cumulative += weight
        if cumulative >= halfway:
            weighted_median = price
            break
    durations = [row["time_to_sell_seconds"] for row in timed if row["time_to_sell_seconds"] is not None]
    return {"count": len(rows), "median": statistics.median(prices),
            "recency_weighted_price": sum(p * w for p, w in zip(prices, weights)) / sum(weights),
            "weighted_median": weighted_median, "min": min(prices), "max": max(prices),
            "median_time_to_sell_seconds": statistics.median(durations) if durations else None,
            # Sales the clock counted and the price ignored, so a reader can see how much of
            # the timing rests on listings the price would not trust. Named to stay clear of
            # the guard that keeps sale rows out of the on-load bundle.
            "stale_excluded": len(timed) - len(rows)}


def stale_listing(tx, max_hours=MAX_TIME_ON_MARKET_HOURS):
    """A sale off a listing that sat longer than the comps window. Its price was set under
    conditions the window is meant to exclude, whatever day it happened to clear on. An
    unknown time on market is not evidence of staleness, so it stays."""
    seconds = tx["time_to_sell_seconds"]
    return seconds is not None and seconds > max_hours * 3600


def retained_summary(rows, now, timed=None):
    """Wide enough to show a roll trades, not to price against, so it carries only what
    answers that. Recency weighting, spread and the rest are what the narrow windows are for,
    and repeating them here would cost every reader half again the download for fields the
    question does not use."""
    full = summarize(rows, now, timed)
    return {key: full[key] for key in ("count", "median", "median_time_to_sell_seconds", "stale_excluded")}


def aggregate(transactions, now, min_primary_comps=MIN_PRIMARY_COMPS):
    """Roll statistics at three widths: 24h, 48h, and everything retained.

    The comparison windows are narrower than retention on purpose - stale sales make poor
    comparables. But a roll is roughly one percent of its slot, so at 48h most of them are
    silent on any given day, and a consumer cannot tell "nobody wants this" from "none traded
    since Tuesday". The retained window answers that: it is too wide to price against, and
    exactly wide enough to show the roll does trade.

    It stays out of `selected` deliberately. Pricing against week-old sales would be a
    silent substitution; reporting them beside the empty window is an informed one.
    """
    groups = defaultdict(list)
    wide = defaultdict(list)
    # The same rows without the staleness filter, kept only to time the roll.
    groups_timed = defaultdict(list)
    wide_timed = defaultdict(list)
    for tx in transactions:
        if not tx["eligible_for_comps"]:
            continue
        sold = parse_time(tx["sold_at"])
        if not now - timedelta(hours=RETENTION_HOURS) <= sold <= now:
            continue
        recent_enough = sold >= now - timedelta(hours=COMPS_WINDOW_HOURS)
        wide_timed[tx["roll_key"]].append(tx)
        if recent_enough:
            groups_timed[tx["roll_key"]].append(tx)
        if stale_listing(tx):
            continue
        wide[tx["roll_key"]].append(tx)
        if recent_enough:
            groups[tx["roll_key"]].append(tx)
    rolls = {}
    for key, retained in sorted(wide.items()):
        rows = groups.get(key, [])
        rows_timed = groups_timed.get(key, [])
        cut = now - timedelta(hours=PRIMARY_HOURS)
        recent = [row for row in rows if parse_time(row["sold_at"]) >= cut]
        recent_timed = [row for row in rows_timed if parse_time(row["sold_at"]) >= cut]
        primary = summarize(recent, now, recent_timed)
        fallback = summarize(rows, now, rows_timed)
        use_primary = len(recent) >= min_primary_comps
        rolls[key] = {"exact_roll": roll_of(retained[0]), "primary_24h": primary, "fallback_48h": fallback,
                      "retained_window": retained_summary(retained, now, wide_timed.get(key, [])),
                      "retained_window_hours": RETENTION_HOURS,
                      "selected_window_hours": PRIMARY_HOURS if use_primary else COMPS_WINDOW_HOURS,
                      "selected": primary if use_primary else fallback,
                      "low_sample": (primary if use_primary else fallback)["count"] < min_primary_comps}
    return rolls


def normalize_prices(payload):
    if isinstance(payload, list):
        payload = {row.get("itemCode"): row for row in payload if isinstance(row, dict)}
    if not isinstance(payload, dict):
        raise CollectionError("Prices payload must be an object or array")
    return payload


def usable_orders(rows, code):
    """Split a side into the orders worth keeping and the ones that are not.

    A price of zero is not a price. The books carry a few orders left at zero since
    mid-2025 - limestone has seven, one of them for a million units - and the whole book
    used to be rejected over them. That cost ammo, grain, lead, limestone, petroleum and
    woodenCase their order book on every single run: zero books in seventy-three snapshots
    on one day alone, which is why they showed as limited feeds. A book with its junk
    dropped is worth incomparably more than no book, so they are dropped and counted.

    A mismatched item code is still fatal. That is the API answering about something else,
    which no amount of filtering makes safe.
    """
    kept, junk = [], []
    for row in rows:
        if not isinstance(row, dict) or row.get("itemCode", code) != code:
            raise CollectionError("Order book item code mismatch")
        price, quantity = number(row.get("price")), number(row.get("quantity"))
        if price is None or quantity is None or price <= 0 or quantity <= 0:
            junk.append(row)
        else:
            kept.append(row)
    return kept, junk


def normalize_book(payload, code):
    if isinstance(payload, dict) and "buyOrders" in payload and "sellOrders" in payload:
        buys, sells = payload["buyOrders"], payload["sellOrders"]
    else:
        rows = payload if isinstance(payload, list) else payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            raise CollectionError("Unrecognized order book schema")
        buys, sells = [], []
        for row in rows:
            side = row.get("type", row.get("orderType")) if isinstance(row, dict) else None
            if side not in ("buy", "sell"):
                raise CollectionError("Order has no valid buy/sell side")
            (buys if side == "buy" else sells).append(row)
    if not isinstance(buys, list) or not isinstance(sells, list):
        raise CollectionError("Order book sides must be arrays")
    buys, buy_junk = usable_orders(buys, code)
    sells, sell_junk = usable_orders(sells, code)
    dropped = buy_junk + sell_junk
    total = len(dropped) + len(buys) + len(sells)
    # A handful of junk orders is the game's own history. A book that is mostly junk is a
    # schema change, and publishing a tenth of a book as though it were whole would be
    # worse than publishing none.
    if total and len(dropped) * 2 > total:
        raise CollectionError(f"Order book is mostly unusable: {len(dropped)} of {total} orders")
    buys = sorted(buys, key=lambda r: number(r["price"]), reverse=True)
    sells = sorted(sells, key=lambda r: number(r["price"]))
    return {"buy_orders": buys, "sell_orders": sells, "dropped_orders": len(dropped),
            "best_bid": number(buys[0]["price"]) if buys else None,
            "best_ask": number(sells[0]["price"]) if sells else None, "raw": payload}


# A trade made by an official for a body they act for names that body beside the player:
# buyerCountryId, sellerMuId and so on. Measured on 1,800 fills of six goods, a quarter were
# bought for a country or a military unit. Without this the Positions page counted a
# minister's purchases for the treasury as their own, and priced their stock off them.
ACTING_FOR = (("Country", "c"), ("Mu", "m"), ("Party", "p"))


def acting_for(raw, side):
    """Whom one side of a fill traded for: "c:<id>", "m:<id>", "p:<id>", or None for themselves."""
    for field, tag in ACTING_FOR:
        body = raw.get(f"{side}{field}Id")
        if isinstance(body, str) and body:
            return f"{tag}:{body}"
    return None


def commodity_sale(raw, code):
    """One market fill of a commodity, or None for anything else.

    The per-item transaction query is filtered by item, not by transaction type, so it
    returns whatever else happened to that item - loot, production, gifts. Those rows carry
    no money at all, and letting one through would move a median with a price it never had.

    Both counterparties are kept. The game shows them on a fill and the equipment path has
    always stored them; dropping them here left the commodity side unable to say who traded
    with whom, which is the whole of a concentration or a spoof question.
    """
    if not isinstance(raw, dict):
        raise CollectionError("Transaction is not an object")
    if raw.get("transactionType") != COMMODITY_TRADE_TYPE or raw.get("itemCode") != code:
        return None
    txid = raw.get("_id", raw.get("id"))
    if not isinstance(txid, str) or not txid:
        raise CollectionError("Transaction has no stable ID")
    money, quantity = number(raw.get("money")), number(raw.get("quantity"))
    if money is None or quantity is None or quantity <= 0 or money <= 0:
        return None
    sold = parse_time(raw.get("createdAt"))
    offered = raw.get("offerCreatedAt")
    # How long the fill waited. The equipment side calls this time_to_sell; it is the same
    # measurement and nobody else publishes it for commodities.
    on_market = None
    if offered:
        seconds = (sold - parse_time(offered)).total_seconds()
        if 0 <= seconds <= MAX_TIME_ON_MARKET_HOURS * 3600:
            on_market = int(seconds)
    return {"id": txid, "sold_at": stamp(sold), "unit_price": money / quantity,
            "quantity": quantity, "time_on_market_seconds": on_market,
            "seller_id": raw.get("sellerId"), "buyer_id": raw.get("buyerId"),
            "seller_for": acting_for(raw, "seller"), "buyer_for": acting_for(raw, "buyer")}


def collect_commodity_trades(client, code, previous, now, max_pages=COMMODITY_TRADE_PAGES):
    """Page one commodity's own fills back to the retention boundary.

    Incremental like the equipment scan: stop once a page reaches sales already held, so a
    steady run reads one page and a cold cache reads to the cap. The type is sent as well as
    the item: the query may ignore it, and commodity_sale filters regardless, so sending it
    can only make the pages denser - which matters most on an item like scraps, where two
    rows in a hundred are sales and the rest is crafting and dismantling.
    """
    cutoff = now - timedelta(hours=RETENTION_HOURS)
    kept = {row["id"]: row for row in previous.get("trades", [])
            if cutoff <= parse_time(row["sold_at"]) <= now}
    known = set(kept)
    cursor, pages, stop = None, 0, None
    for _ in range(max_pages):
        params = {"itemCode": code, "transactionType": COMMODITY_TRADE_TYPE,
                  "limit": COMMODITY_TRADE_LIMIT}
        if cursor:
            params["cursor"] = cursor
        rows, cursor = page_data(client.call("transaction.getPaginatedTransactions", params,
                                            attempts=COMMODITY_TRADE_ATTEMPTS,
                                            timeout=COMMODITY_TRADE_TIMEOUT_SECONDS))
        pages += 1
        reached_known = False
        oldest = None
        for raw in rows:
            sale = commodity_sale(raw, code)
            if sale is None:
                continue
            sold = parse_time(sale["sold_at"])
            # `now` is the clock the run started on, and a long run keeps paging while the
            # market keeps trading, so a sale newer than it is ordinary rather than
            # suspicious. It belongs to the next run. Raising here aborted the whole item
            # for a row that was merely early.
            if sold > now:
                continue
            oldest = sold if oldest is None or sold < oldest else oldest
            reached_known = reached_known or sale["id"] in known
            if cutoff <= sold <= now:
                kept[sale["id"]] = sale
        if not cursor:
            stop = "end_of_history"
        elif oldest is not None and oldest < cutoff - timedelta(seconds=1):
            stop = "retention_boundary"
        elif reached_known:
            stop = "known_history"
        if stop:
            break
    return (sorted(kept.values(), key=lambda row: (row["sold_at"], row["id"]), reverse=True),
            pages, stop or f"page_cap_{max_pages}")


def collect_commodity_trades_all(client, commodities, now):
    """Fill in commodity's fills, with whatever run time is left over.

    Runs after the market scan, on a fixed slice of wall clock, longest-waiting item first.
    The equipment history is what this collector exists for and the trades are incremental:
    an item that does not get its page this run gets it on the next one. Ordering by how
    long each has waited is what makes that fair without keeping a cursor - a run picks up
    where the last one ran out.
    """
    started = time.monotonic()
    fetched, failed, skipped = [], [], []
    # A counter rather than a clock: every item attempted in one run would share a timestamp,
    # and the rotation would collapse back to alphabetical. Never attempted sorts first, then
    # least recently attempted.
    turn = max((row.get("trades_turn") or 0) for row in commodities.values()) if commodities else 0
    order = sorted(commodities, key=lambda code: (commodities[code].get("trades_turn") or 0, code))
    for code in order:
        row = commodities[code]
        spent = time.monotonic() - started
        remaining = (client.deadline - time.monotonic()) if getattr(client, "deadline", None) is not None else None
        if spent >= COMMODITY_TRADE_BUDGET_SECONDS or (remaining is not None and remaining < COMMODITY_TRADE_RESERVE_SECONDS):
            skipped.append(code)
            row["trades_status"] = "skipped"
            # Not into trades_error: running out of time is this run's news, and writing it
            # there erased why the item failed the last time it was actually tried. An item
            # that has never once returned a page looks identical to a quiet one unless the
            # reason survives the runs in between.
            row["trades_skip_reason"] = "out of time this run; the next run continues"
            continue
        # Taken before the attempt, not after it: ordering on the last success sent a
        # chronically failing item back to the head of the queue every run, and it spent the
        # slice again before anything behind it was reached.
        turn += 1
        row["trades_turn"] = turn
        row["trades_attempted_at"] = stamp(now)
        try:
            trades, pages, stop = collect_commodity_trades(client, code, row, now)
            row.update(trades=trades, trade_count=len(trades), trades_fetched_at=stamp(now),
                       trades_pages=pages, trades_stop=stop, trades_status="ok")
            row.pop("trades_error", None)
            row.pop("trades_skip_reason", None)
            fetched.append(f"{code} {len(trades)} ({stop})")
        except (CollectionError, ApiError) as exc:
            # Keep whatever was already held; a missed page is a gap, not a reason to forget
            # the week. And it is not an outage either: a commodity row exists to say what
            # the thing costs and what the book looks like, and both survive a failed page,
            # so this is recorded where a reader can see it rather than in the run's health.
            row["trades_status"] = "error"
            row["trades_error"] = str(exc)
            row["trades_failed_at"] = stamp(now)
            row.pop("trades_skip_reason", None)
            failed.append(f"{code}: {exc}")
    # The pass used to run silently, so the only evidence of an item that never returns a
    # page was a zero in the published feed, which reads as a quiet market rather than a
    # missing one.
    print(f"Commodity trades: {len(fetched)} fetched, {len(failed)} failed, "
          f"{len(skipped)} left for the next run", flush=True)
    for line in fetched + failed:
        print(f"  {line}", flush=True)
    return commodities


def name_candidates(payload):
    """Account ids worth a name, busiest first.

    Weighted by the gold each account has standing in the books and has moved in the fills
    the cache still holds, so the accounts that actually shape a price are named first and
    the long tail is named eventually.
    """
    weight = defaultdict(float)
    for row in payload.get("commodities", {}).values():
        book, mid = row.get("order_book") or {}, number(row.get("price"))
        for side in ("buy_orders", "sell_orders"):
            for order in book.get(side) or []:
                uid, price, quantity = order.get("user"), number(order.get("price")), number(order.get("quantity"))
                if not isinstance(uid, str) or price is None or quantity is None:
                    continue
                if mid and not (mid / OFF_MARKET_BAND <= price <= mid * OFF_MARKET_BAND):
                    continue
                weight[uid] += price * quantity
        for trade in row.get("trades") or []:
            for uid in (trade.get("seller_id"), trade.get("buyer_id")):
                if isinstance(uid, str):
                    weight[uid] += (number(trade.get("unit_price")) or 0) * (number(trade.get("quantity")) or 0)
    for category in payload.get("categories", {}).values():
        for trade in category.get("transactions") or []:
            for uid in (trade.get("seller_id"), trade.get("buyer_id")):
                if isinstance(uid, str):
                    weight[uid] += number(trade.get("money")) or 0
    return [uid for uid, _ in sorted(weight.items(), key=lambda kv: (-kv[1], kv[0]))]


def collect_user_names(client, payload, previous, now, fighters=()):
    """Put a player's name to the id every order and every fill carries.

    The game shows both sides of a trade by name and the API will too, one account per call:
    user.getUserLite is the only procedure that answered, and no batch shape exists. So this
    takes a slice of the run, spends it on the accounts that matter most, and keeps what it
    learns - a name is not a price and does not go stale in fifteen minutes.
    """
    users = dict(previous or {})
    stale = now - timedelta(days=USER_NAME_REFRESH_DAYS)
    started = time.monotonic()
    for uid in name_candidates(payload):
        known = users.get(uid)
        if known and known.get("username") and parse_time(known["fetched_at"]) > stale:
            continue
        remaining = (client.deadline - time.monotonic()) if getattr(client, "deadline", None) is not None else None
        if time.monotonic() - started >= USER_NAME_BUDGET_SECONDS or (remaining is not None and remaining < 30):
            break
        try:
            raw = client.call("user.getUserLite", {"userId": uid}, attempts=COMMODITY_TRADE_ATTEMPTS)
        except (CollectionError, ApiError):
            # A name that does not arrive is not an outage: the ledger shows the id until
            # some later run gets it, and the ranking brings it back round.
            continue
        name = raw.get("username") if isinstance(raw, dict) else None
        if not isinstance(name, str) or not name:
            continue
        # Only what a ledger shows. The rest of getUserLite is that account's private
        # bookkeeping - last connection, notification checkpoints - and is none of ours.
        users[uid] = {"username": name, "country": raw.get("country"), "fetched_at": stamp(now)}
    sweep = sorted((uid for uid, row in users.items()
                    if row.get("fetched_at") and parse_time(row["fetched_at"]) <= stale),
                   key=lambda uid: users[uid]["fetched_at"])[:USER_NAME_SWEEP]
    started = time.monotonic()
    for uid in sweep:
        remaining = (client.deadline - time.monotonic()) if getattr(client, "deadline", None) is not None else None
        if time.monotonic() - started >= USER_NAME_SWEEP_SECONDS or (remaining is not None and remaining < 30):
            break
        try:
            raw = client.call("user.getUserLite", {"userId": uid}, attempts=1)
        except (CollectionError, ApiError):
            raw = None
        name = raw.get("username") if isinstance(raw, dict) else None
        if isinstance(name, str) and name:
            users[uid] = {"username": name, "country": raw.get("country"), "fetched_at": stamp(now)}
        else:
            # not answered: keep the name, move it to the back of the queue
            users[uid] = {**users[uid], "fetched_at": stamp(now)}
    started, asked = time.monotonic(), 0
    for uid in fighters:
        if asked >= FIGHTER_NAMES_PER_RUN or time.monotonic() - started >= FIGHTER_NAMES_SECONDS:
            break
        remaining = (client.deadline - time.monotonic()) if getattr(client, "deadline", None) is not None else None
        if remaining is not None and remaining < 30:
            break
        if (users.get(uid) or {}).get("country"):
            continue
        asked += 1
        try:
            raw = client.call("user.getUserLite", {"userId": uid}, attempts=1)
        except (CollectionError, ApiError):
            continue
        name = raw.get("username") if isinstance(raw, dict) else None
        if isinstance(name, str) and name:
            users[uid] = {"username": name, "country": raw.get("country"), "fetched_at": stamp(now)}
    return users


def collect_commodities(client, previous, now):
    try:
        prices = normalize_prices(client.call("itemTrading.getPrices"))
        price_error = None
    except CollectionError as exc:
        prices, price_error = {}, str(exc)
    result = {}
    for code, name in COMMODITIES.items():
        old = copy.deepcopy(previous.get(code, {}))
        row = {**old, "item_code": code, "name": name, "attempted_at": stamp(now), "errors": []}
        try:
            if price_error:
                raise CollectionError(price_error)
            raw = prices.get(code)
            price = number(raw.get("price")) if isinstance(raw, dict) else number(raw)
            if price is None or price <= 0:
                raise CollectionError(f"Missing or invalid price for {code}")
            row.update(price=price, price_raw=raw, price_fetched_at=stamp(now), price_status="ok")
        except CollectionError as exc:
            row["price_status"] = "error"
            row["errors"].append(str(exc))
        try:
            book = normalize_book(client.call("tradingOrder.getTopOrders", {"itemCode": code, "limit": 100}), code)
            row.update(order_book=book, book_fetched_at=stamp(now), book_status="ok")
        except CollectionError as exc:
            row["book_status"] = "error"
            row["errors"].append(str(exc))
        # Trades are collected after the market scan, by collect_commodity_trades_all.
        # What is already held carries forward until then.
        row["trades"] = old.get("trades", [])
        row["trade_count"] = len(row["trades"])
        row["trades_status"] = old.get("trades_status", "pending")
        row["status"] = "error" if row["errors"] else "ok"
        # Retention applies to commodity observations too; never resurrect old prices.
        row["trades"] = [t for t in row.get("trades", [])
                         if parse_time(t["sold_at"]) >= now - timedelta(hours=RETENTION_HOURS)]
        row["trade_count"] = len(row["trades"])
        for time_key, value_keys in (("price_fetched_at", ("price", "price_raw")), ("book_fetched_at", ("order_book",))):
            if row.get(time_key) and parse_time(row[time_key]) < now - timedelta(hours=RETENTION_HOURS):
                for key in value_keys:
                    row.pop(key, None)
                row.pop(time_key, None)
        result[code] = row
    return result


def collect(client, previous=None, now=None, max_pages=1000, fighters=()):
    # Use the exact precision written to JSON so weighted summaries recompute identically.
    now = parse_time(stamp(now or utcnow()))
    previous = previous or {}
    manifest = categories()
    commodities = collect_commodities(client, previous.get("commodities", {}), now)
    results = collect_market(client, manifest, previous.get("categories", {}), now, max_pages)
    collect_commodity_trades_all(client, commodities, now)
    users = collect_user_names(client, {"commodities": commodities, "categories": results},
                               previous.get("users", {}), now, fighters=fighters)
    for code, row in results.items():
        print(f"{code}: {row['status']}, {row['transaction_count']} cached, {row['pages_fetched']} shared pages", flush=True)
    for code, row in commodities.items():
        if row["errors"]:
            print(f"{code}: {'; '.join(row['errors'])}", flush=True)
    failed = [code for code, row in results.items() if row["status"] != "ok"]
    failed_inputs = [code for code, row in commodities.items()
                     if row["status"] != "ok" and code in REQUIRED_COMMODITIES]
    degraded_inputs = [code for code, row in commodities.items()
                       if row["status"] != "ok" and code not in REQUIRED_COMMODITIES]
    quality_issues = sum(row["quality_issue_count"] for row in results.values())
    status = "ok" if not failed and not failed_inputs and not quality_issues else "degraded"
    return {
        "schema_version": SCHEMA_VERSION, "generated_at": stamp(now),
        "updated_at": stamp(now) if status == "ok" else previous.get("updated_at"),
        "status": status, "source": {"base_url": client.base_url,
                                     "attribution": attribution(client.base_url), "read_only": True},
        "policy": {"retention_hours": RETENTION_HOURS, "comps_window_hours": COMPS_WINDOW_HOURS,
                   "max_time_on_market_hours": MAX_TIME_ON_MARKET_HOURS,
                   "primary_hours": PRIMARY_HOURS, "min_primary_comps": MIN_PRIMARY_COMPS,
                   "full_condition_only": True, "recency_half_life_hours": RECENCY_HALF_LIFE_HOURS,
                   "incremental_overlap_hours": OVERLAP_HOURS, "full_rescan_interval_hours": FULL_RESCAN_HOURS,
                   "backstop_hours": BACKSTOP_HOURS,
                   "scan_mode": "shared_itemMarket_stream"},
        "health": {"category_count": 36, "categories_ok": 36 - len(failed), "failed_categories": failed,
                   "failed_commodities": failed_inputs, "degraded_commodities": degraded_inputs, "quality_issue_count": quality_issues,
                   "request_count": client.requests, "transaction_count": sum(row["transaction_count"] for row in results.values())},
        "commodities": commodities, "categories": {cat["item_code"]: results[cat["item_code"]] for cat in manifest},
        "users": users,
    }


def epoch(value):
    return int(parse_time(value).timestamp())


def shard_rows(code, category):
    """Compact sale rows for one item: [unit_price, sold_at, time_to_sell, roll_index].

    The roll index covers every roll seen in the retained window, which is wider than the
    comparison window, so a consumer can recompute statistics over more history than the
    published summaries use.
    """
    rows, keys = [], {}
    for stored in category["transactions"]:
        tx = unpack_transaction(stored, code)
        if not tx["eligible_for_comps"]:
            continue
        index = keys.setdefault(tx["roll_key"], len(keys))
        duration = tx["time_to_sell_seconds"]
        rows.append([tx["unit_price"], epoch(tx["sold_at"]),
                     None if duration is None else int(duration), index])
    rows.sort(key=lambda row: (row[1], row[0], row[3]))
    return rows, [json.loads(key) for key in keys]


def build_shard(code, category, payload, valued=None):
    rows, rolls = shard_rows(code, category)
    return {"item_code": code, "name": category["name"], "tier": category["tier"],
            "valuation": valued,
            "rarity": category["rarity"], "slot": category["slot"],
            "generated_at": payload["generated_at"], "status": category["status"],
            "last_success_at": category["last_success_at"],
            "coverage_start": min((row[1] for row in rows), default=None),
            "rolls": rolls, "summary": category["rolls"], "sales": rows}


SCRAP_YIELDS = {"common": 6, "uncommon": 18, "rare": 54, "epic": 162, "legendary": 486, "mythic": 1458}
SCRAP_WINDOW_HOURS, SCRAP_RECENT_HOURS, SCRAP_RECENT_KEEP = 168, 24, 40


SCRAP_BID_GAP_HOURS = 2   # a sale with no book reading this close before it has no bid of its own


def scrap_bids(books_dir, now, oldest_hours, code="scraps"):
    """The best bid for scraps at every captured snapshot, oldest first: [(time, bid)].

    Read from the full captures rather than the served history, which reaches back three
    days where a week of gear sales needs seven."""
    books_dir = Path(books_dir) if books_dir is not None else None
    if books_dir is None or not books_dir.exists():
        return []
    cutoff = now - timedelta(hours=oldest_hours + 1)
    out = []
    for path in sorted(books_dir.glob("*.jsonl")):
        try:
            day = datetime.strptime(path.stem, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if day < cutoff - timedelta(days=1) or day > now:
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip() or f'"{code}"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                raise CollectionError("Book history file holds a line that is not JSON")
            stamped = parse_time(row.get("t"))
            if stamped < cutoff or stamped > now:
                continue
            sides = row.get(code)
            bid = isinstance(sides, dict) and (sides.get("b") or [[None]])[0][0]
            if bid:
                out.append((stamped, round(number(bid), 3)))
    out.sort(key=lambda row: row[0])
    return out


def build_scrap(payload, now=None, books_dir=None):
    """For buying gear to dismantle: each rarity's sale prices over the last week, and its
    cheapest sales of the last day.

    Dismantling yields a fixed number of scraps per rarity, so whether a piece was worth
    breaking depends only on its price against the scrap price, which moves. The prices are
    therefore published raw rather than judged here: per rarity, [unit_price, count] pairs
    (to three significant figures, which keeps a week of epics to a few hundred pairs and is
    within half a percent of any price), from which a reader
    works out how many sold under any scrap price, and by how much. Prices are what sellers
    listed; the buyer's own market tax comes on top and is the reader's to add.

    With the book captures, each sale also carries the scrap bid of the last snapshot before
    it (within SCRAP_BID_GAP_HOURS), so a reader can judge it against the scrap price of its
    own time rather than today's: "then" is [unit_price, bid_then, count]; each recent row
    gains its bid then; "items" is every piece's [name, sales, median, lowest, under], under
    counting sales at or below their scraps' worth then (before tax); "hours" is, by UTC
    hour of the sale, [sales, under] for the sales with a bid then."""
    now = now or parse_time(payload["generated_at"])
    since, recent_since = now - timedelta(hours=SCRAP_WINDOW_HOURS), now - timedelta(hours=SCRAP_RECENT_HOURS)
    bids = scrap_bids(books_dir, now, SCRAP_WINDOW_HOURS)
    times = [row[0] for row in bids]
    gap = timedelta(hours=SCRAP_BID_GAP_HOURS)

    def bid_then(sold):
        i = bisect.bisect_right(times, sold) - 1
        return bids[i][1] if i >= 0 and sold - times[i] <= gap else None

    prices = {r: {} for r in SCRAP_YIELDS}
    then = {r: {} for r in SCRAP_YIELDS}
    recent = {r: [] for r in SCRAP_YIELDS}
    items = {r: {} for r in SCRAP_YIELDS}
    hours = {r: [[0, 0] for _ in range(24)] for r in SCRAP_YIELDS}
    for code, category in payload["categories"].items():
        rarity = category.get("rarity")
        if rarity not in SCRAP_YIELDS:
            continue
        scraps = SCRAP_YIELDS[rarity]
        for stored in category.get("transactions") or []:
            tx = unpack_transaction(stored, code)
            if not tx["eligible_for_comps"] or tx["unit_price"] is None:
                continue
            sold = parse_time(tx["sold_at"])
            if sold < since or sold > now:
                continue
            price = round(tx["unit_price"], 3)
            bucket = float(f"{price:.3g}")
            prices[rarity][bucket] = prices[rarity].get(bucket, 0) + 1
            b = bid_then(sold)
            under = b is not None and price <= scraps * b
            if b is not None:
                then[rarity][(bucket, b)] = then[rarity].get((bucket, b), 0) + 1
                hours[rarity][sold.hour][0] += 1
                hours[rarity][sold.hour][1] += int(under)
            row = items[rarity].setdefault(category["name"], [[], 0])
            row[0].append(price)
            row[1] += int(under)
            if sold >= recent_since:
                recent[rarity].append([category["name"], price, int((now - sold).total_seconds() // 60), b])
    out = {}
    for rarity, scraps in SCRAP_YIELDS.items():
        cheapest = sorted(recent[rarity], key=lambda row: (row[1], row[2]))[:SCRAP_RECENT_KEEP]
        pieces = [[name, len(ps), round(statistics.median(ps), 3), min(ps), under]
                  for name, (ps, under) in items[rarity].items()]
        pieces.sort(key=lambda row: (-row[1], row[0]))
        out[rarity] = {"scraps": scraps, "sales": sum(prices[rarity].values()),
                       "prices": [[p, n] for p, n in sorted(prices[rarity].items())],
                       "then": [[p, b, n] for (p, b), n in sorted(then[rarity].items())],
                       "recent": cheapest, "items": pieces, "hours": hours[rarity]}
    return {"schema_version": SCHEMA_VERSION, "generated_at": payload["generated_at"],
            "window_hours": SCRAP_WINDOW_HOURS, "recent_hours": SCRAP_RECENT_HOURS,
            "bids": len(bids), "bid_range": [min(b for _, b in bids), max(b for _, b in bids)] if bids else None,
            "rarities": out}


def build_summary(payload):
    """Every item's roll statistics with no sale rows: one small fetch answers any price."""
    return {"schema_version": SCHEMA_VERSION, "generated_at": payload["generated_at"],
            "updated_at": payload["updated_at"], "status": payload["status"],
            "policy": payload["policy"],
            "commodities": {code: {key: value for key, value in row.items()
                                   if key not in ("order_book", "price_raw", "trades")}
                            for code, row in payload["commodities"].items()},
            "categories": {code: {"name": row["name"], "tier": row["tier"], "rarity": row["rarity"],
                                  "slot": row["slot"], "status": row["status"],
                                  "last_success_at": row["last_success_at"],
                                  "transaction_count": row["transaction_count"], "rolls": row["rolls"],
                                  "price_shape": row.get("price_shape")}
                           for code, row in payload["categories"].items()}}


def build_trades(code, row, payload):
    """One commodity's fills, compact, newest last.

    [unit_price, sold_at, quantity, seconds_on_market, seller_id, buyer_id] - the same row
    shape the equipment shards use, plus the quantity, because a commodity trades in size and
    a candle without volume is half a candle. Bars are the consumer's to build: the window
    that suits a fifteen-minute collector is not the window that suits a chart, and
    aggregating here would throw away the choice. The counterparties ride along because a
    ledger of who traded with whom is what tells a wall from real demand, and a row already
    carries them.
    """
    rows = [[t["unit_price"], epoch(t["sold_at"]), t["quantity"], t["time_on_market_seconds"],
             t.get("seller_id"), t.get("buyer_id"),
             t.get("seller_for", "?"), t.get("buyer_for", "?")]
            for t in row.get("trades", [])]
    rows.sort(key=lambda r: (r[1], r[0]))
    return {"item_code": code, "name": row["name"], "generated_at": payload["generated_at"],
            "status": row.get("trades_status", "error"),
            "trades_fetched_at": row.get("trades_fetched_at"),
            "retention_hours": RETENTION_HOURS,
            # seller_for / buyer_for: whom that side traded for - "c:<country>", "m:<military
            # unit>", "p:<party>" - or null for themselves. Fills kept from before the field
            # existed carry "?" until they age out of the retention window.
            "columns": ["unit_price", "sold_at", "quantity", "seconds_on_market",
                        "seller_id", "buyer_id", "seller_for", "buyer_for"],
            "sales": rows}


FLOW_WINDOWS = (1, 6, 24, 48)
FLOW_PERCENTILES = (1, 2, 5, 10)


def whale_ranking(rows, percentile):
    """Accounts ranked by the gold they moved, and the top slice of them.

    Ranked across every good rather than within one, because that is what makes an account
    a whale rather than a regular of a thin market. An account qualifies only with three
    trades or two different goods: without that, whoever happened to be on the other side
    of one large fill ranks alongside the people who trade all day.
    """
    accounts = {}
    for row in rows:
        for user in (row.get("seller_id"), row.get("buyer_id")):
            if not user:
                continue
            held = accounts.setdefault(user, {"gold": 0.0, "trades": 0, "goods": set()})
            held["gold"] += row["gold"]
            held["trades"] += 1
            held["goods"].add(row["code"])
    ranked = sorted((uid for uid, a in accounts.items()
                     if a["trades"] >= 3 or len(a["goods"]) >= 2),
                    key=lambda uid: -accounts[uid]["gold"])
    take = max(1, round(len(ranked) * percentile / 100)) if ranked else 0
    return set(ranked[:take]), len(ranked), take, ranked, accounts


def flow_rows(payload, now):
    """Every retained commodity fill, flattened, newest window first."""
    cutoff = now - timedelta(hours=max(FLOW_WINDOWS))
    rows = []
    for code, row in payload["commodities"].items():
        for trade in row.get("trades") or []:
            sold = parse_time(trade["sold_at"])
            if sold < cutoff:
                continue
            rows.append({"code": code, "t": sold,
                         "gold": trade["unit_price"] * trade["quantity"],
                         "qty": trade["quantity"],
                         "seller_id": trade.get("seller_id"),
                         "buyer_id": trade.get("buyer_id")})
    return rows


def age_minutes(stamped, now):
    """How long ago a stamp was, in whole minutes, or None if it never happened."""
    if not stamped:
        return None
    return max(0, round((now - parse_time(stamped)).total_seconds() / 60))


def fill_sides(rows, series):
    """Which side started each fill: a buyer taking a listing ("b") or a seller filling a
    standing buy order ("s"). The game's record names both parties but not whose order was
    waiting, so this is the usual estimate (Lee and Ready): a fill above the mid of the last
    book read before it was bought, below it sold; at the mid, or with no book read, it goes
    by the price move from the good's previous fill, up bought and down sold, and an unmoved
    price keeps the previous fill's side. Returns {id(row): "b" | "s"}; fills it cannot place
    (the good's first fill, at the mid, with no book) are left out."""
    stamps = [s for s, _ in series]
    out, by_code = {}, {}
    for r in rows:
        by_code.setdefault(r["code"], []).append(r)
    for code, mine in by_code.items():
        mine.sort(key=lambda r: r["t"])
        last_price, last_side = None, None
        for r in mine:
            price = r["gold"] / r["qty"] if r["qty"] else None
            if price is None:
                continue
            side = None
            i = bisect.bisect_right(stamps, r["t"]) - 1
            mid = series[i][1].get(code) if i >= 0 else None
            if mid:
                if price > mid * (1 + 1e-9):
                    side = "b"
                elif price < mid * (1 - 1e-9):
                    side = "s"
            if side is None and last_price is not None:
                side = "b" if price > last_price else "s" if price < last_price else last_side
            if side:
                out[id(r)] = side
            last_price, last_side = price, side or last_side
    return out


def build_flow(payload, now=None, books_dir=None):
    """What is clearing, how fast, and whose money is behind it - as one small file.

    The trade shards hold every fill and come to thirteen megabytes across the twenty-three
    goods, which is not something a page can read on load just to draw a summary row. The
    arithmetic belongs here anyway: the collector already has every row in memory, and doing
    it once a run beats every reader doing it again.
    """
    now = now or parse_time(payload["generated_at"])
    rows = flow_rows(payload, now)
    # Bought and sold: each fill against the book read just before it (fill_sides).
    series = []
    if books_dir is not None:
        since = now - timedelta(hours=max(FLOW_WINDOWS) + 1)
        days = {since.date() + timedelta(days=n) for n in range((now.date() - since.date()).days + 1)}
        series = snapshot_mids(books_dir, now, max(FLOW_WINDOWS) + 1, days)
    sides = fill_sides(rows, series)
    whales = {}
    ranked, accounts = [], {}
    for pct in FLOW_PERCENTILES:
        members, qualified, take, ranked, accounts = whale_ranking(rows, pct)
        whales[pct] = {"members": members, "qualified": qualified, "take": take}
    # The widest slice, published in rank order so a reader can cut it narrower without
    # asking again. Names are not included: users.json already has them, and most of these
    # accounts are never looked at.
    widest = whales[max(FLOW_PERCENTILES)]["take"]
    roster = [[uid, round(accounts[uid]["gold"], 2)] for uid in ranked[:widest]]

    goods = {}
    for code, row in payload["commodities"].items():
        mine = [r for r in rows if r["code"] == code]
        book = row.get("order_book") or {}
        bid, ask = book.get("best_bid"), book.get("best_ask")
        windows = {}
        for hours in FLOW_WINDOWS:
            since = now - timedelta(hours=hours)
            slice_ = [r for r in mine if r["t"] >= since]
            windows[str(hours)] = {"gold": round(sum(r["gold"] for r in slice_), 3),
                                   "units": sum(r["qty"] for r in slice_),
                                   "fills": len(slice_),
                                   # units a buyer took from listings / sold into buy orders
                                   "bought": sum(r["qty"] for r in slice_ if sides.get(id(r)) == "b"),
                                   "sold": sum(r["qty"] for r in slice_ if sides.get(id(r)) == "s")}
        # Against the history actually held: a good first collected an hour ago has an hour
        # of rows, and dividing those by forty-eight would read as a market on fire.
        # Today's VWAP, from 00:00 UTC: the reference the page's Setup reading measures the
        # price against (with the book's lean, the one pairing that held in both halves).
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        today = [r for r in mine if r["t"] >= midnight]
        today_units = sum(r["qty"] for r in today)
        vwap_today = ({"price": round(sum(r["gold"] for r in today) / today_units, 6), "units": today_units,
                       "fills": len(today)} if today_units else None)
        oldest = min((r["t"] for r in mine), default=now)
        span = max(1.0, min(float(max(FLOW_WINDOWS)), (now - oldest).total_seconds() / 3600))
        share = {}
        for pct in FLOW_PERCENTILES:
            members = whales[pct]["members"]
            day = [r for r in mine if r["t"] >= now - timedelta(hours=24)]
            total = sum(r["gold"] for r in day)
            touched = sum(r["gold"] for r in day if r["seller_id"] in members or r["buyer_id"] in members)
            bought = sum(r["gold"] for r in day if r["buyer_id"] in members)
            sold = sum(r["gold"] for r in day if r["seller_id"] in members)
            share[str(pct)] = {"share": round(touched / total * 100, 2) if total else None,
                               "net": round(bought - sold, 3)}
        goods[code] = {"item_code": code, "name": row["name"], "status": row["status"],
                       "price": row.get("price"), "bid": bid, "ask": ask,
                       "spread_pct": round((ask - bid) / bid * 100, 4) if bid and ask else None,
                       "bid_orders": len(book.get("buy_orders") or []),
                       "ask_orders": len(book.get("sell_orders") or []),
                       "bid_levels": len({o["price"] for o in (book.get("buy_orders") or [])}),
                       "ask_levels": len({o["price"] for o in (book.get("sell_orders") or [])}),
                       "span_hours": round(span, 2), "windows": windows, "whales": share,
                       "vwap_today": vwap_today,
                       # When these velocity numbers were last measured, which is not when
                       # this file was written. Prices and the book are re-read every run;
                       # fills are read a few items at a time in rotation, so a good's
                       # windows can be an hour old under a five minute old file. A reader
                       # that shows the file's age for both reports the fresh half.
                       "trades_status": row.get("trades_status"),
                       "trades_fetched_at": row.get("trades_fetched_at"),
                       "trades_age_minutes": age_minutes(row.get("trades_fetched_at"), now)}
    measured = [g["trades_age_minutes"] for g in goods.values() if g["trades_age_minutes"] is not None]
    return {"schema_version": SCHEMA_VERSION, "generated_at": payload["generated_at"],
            "status": payload["status"],
            # The headline freshness of the fills, so a page can say how old the oldest
            # thing it is drawing is without walking every good itself.
            "trades_freshness": {"measured": len(measured), "goods": len(goods),
                                 "newest_minutes": min(measured) if measured else None,
                                 "oldest_minutes": max(measured) if measured else None},
            "windows": list(FLOW_WINDOWS), "percentiles": list(FLOW_PERCENTILES),
            "whale_accounts": {str(p): {"qualified": whales[p]["qualified"], "whales": whales[p]["take"]}
                               for p in FLOW_PERCENTILES},
            "whale_roster": {"columns": ["user", "gold"], "ranked": roster},
            "fills": len(rows), "goods": goods}


TRADE_ARCHIVE_COLUMNS = ("item", "unit_price", "second_of_day", "quantity",
                         "seconds_on_market", "seller", "buyer", "id",
                         "seller_for", "buyer_for")
# The id stays in its old place so rows written before the last two columns existed still
# join on it. seller_for / buyer_for are whom that side traded for - "c:<country>",
# "m:<military unit>", "p:<party>" - or null for themselves, exactly as in the trade shards;
# "?" means the fill was collected before the game's labels were (30 Nov 2026, 17:26 UTC).
# Without them the archive forgot, a week on, which fills were a treasury's.
ARCHIVE_ID, ARCHIVE_SELLER_FOR, ARCHIVE_BUYER_FOR = 7, 8, 9


def build_trade_archive(payload, now):
    """Commodity fills grouped into whole UTC days, the way equipment sales already are.

    The rolling window forgets: seven days back, a fill is gone from the cache and from the
    published shard, and nothing kept it. Whose money moved through a market is the kind of
    question that gets asked about last month, so it has to survive somewhere that does not
    depend on a browser being open at the right moment.

    Written columnar, with the accounts and item codes lifted into their own tables and the
    timestamp reduced to a second of the day. A day is about fifty thousand fills: eleven
    megabytes written plainly, two like this, and gzip takes it to under one. The equipment
    archive costs about three hundred megabytes a year and this costs about two hundred,
    which is the difference between a record worth keeping and a second size problem.
    """
    today = now.date()
    days = defaultdict(list)
    for code, row in payload["commodities"].items():
        for trade in row.get("trades") or []:
            sold = parse_time(trade["sold_at"])
            if sold.date() < today:
                days[sold.date().isoformat()].append((code, sold, trade))
    out = {}
    for day, rows in days.items():
        midnight = parse_time(day + "T00:00:00.000Z")
        # Ordered by the second that is stored, not by the millisecond that is not: sorting
        # on a precision the file does not keep makes a rewrite of the same day come out in
        # a different order every run, and an archive that rewrites is not an archive.
        placed = sorted(((code, int((sold - midnight).total_seconds()), t) for code, sold, t in rows),
                        key=lambda item: (item[1], item[2]["id"]))
        users = sorted({u for _, _, t in placed for u in (t.get("seller_id"), t.get("buyer_id")) if u})
        codes = sorted({code for code, _, _ in placed})
        seat = {user: index for index, user in enumerate(users)}
        slot = {code: index for index, code in enumerate(codes)}
        out[day] = {"schema_version": SCHEMA_VERSION, "date": day, "sale_count": len(placed),
                    "items": codes, "users": users,
                    "columns": list(TRADE_ARCHIVE_COLUMNS),
                    "sales": [[slot[code], t["unit_price"], second, t["quantity"],
                               t.get("time_on_market_seconds"),
                               seat.get(t.get("seller_id"), -1), seat.get(t.get("buyer_id"), -1),
                               t["id"], t.get("seller_for", "?"), t.get("buyer_for", "?")]
                              for code, second, t in placed]}
    return out


def write_trade_archive(payload, archive_dir, now):
    """Write-once per day, merged by fill id so a run that missed rows can still fill them in."""
    written = 0
    for day, record in build_trade_archive(payload, now).items():
        target = Path(archive_dir) / "trades" / f"{day}.json.gz"
        existing = None
        if target.exists():
            with gzip.open(target, "rt", encoding="utf-8") as handle:
                existing = json.load(handle)
        if existing:
            record = merge_trade_days(existing, record)
        if record != existing:
            target.parent.mkdir(parents=True, exist_ok=True)
            body = json.dumps(record, separators=(",", ":"), sort_keys=True).encode("utf-8")
            temporary = target.with_suffix(".tmp")
            with gzip.open(temporary, "wb", compresslevel=9) as handle:
                handle.write(body)
            temporary.replace(target)
            written += 1
    return written


def merge_trade_days(existing, fresh):
    """Two days of the same shape, joined on the fill id, rebuilt against one set of tables."""
    def expand(record):
        items, users = record.get("items", []), record.get("users", [])
        for row in record.get("sales", []):
            labels = row[ARCHIVE_SELLER_FOR:ARCHIVE_BUYER_FOR + 1] if len(row) > ARCHIVE_BUYER_FOR else ["?", "?"]
            yield row[ARCHIVE_ID], (items[row[0]] if 0 <= row[0] < len(items) else None,
                                    row[1], row[2], row[3], row[4],
                                    users[row[5]] if 0 <= row[5] < len(users) else None,
                                    users[row[6]] if 0 <= row[6] < len(users) else None,
                                    labels[0], labels[1])
    joined = dict(expand(existing))
    # A label once known is kept: a later run whose cached copy predates the labels says "?"
    # about a fill an earlier run had already labelled.
    for key, row in expand(fresh):
        old = joined.get(key)
        if old:
            row = row[:7] + tuple(new if new != "?" else was for new, was in zip(row[7:], old[7:]))
        joined[key] = row
    rows = sorted(joined.items(), key=lambda pair: (pair[1][2], pair[0]))
    items = sorted({r[0] for _, r in rows if r[0]})
    users = sorted({u for _, r in rows for u in (r[5], r[6]) if u})
    slot = {code: index for index, code in enumerate(items)}
    seat = {user: index for index, user in enumerate(users)}
    return {"schema_version": SCHEMA_VERSION, "date": fresh["date"], "sale_count": len(rows),
            "items": items, "users": users, "columns": list(TRADE_ARCHIVE_COLUMNS),
            "sales": [[slot.get(r[0], -1), r[1], r[2], r[3], r[4],
                       seat.get(r[5], -1), seat.get(r[6], -1), key, r[7], r[8]] for key, r in rows]}


# ---- Candles ----------------------------------------------------------------------------
# Hourly bars for every commodity, back to the first archived day (8 Sep 2026). The trade
# shards are a megabyte a good and stop at seven days; a chart wants months and should not
# make a phone download every fill to draw them. Each archived day is turned into bars once
# and kept beside it (data/archive/candles/<day>.json, ~40 kB), so a run reads small files
# rather than re-reading every fill since September; the last few days are rebuilt each run
# because the trade archive still rewrites them. Today comes from the rolling cache.
# Coarser bars (4h, 1d) are the page's to make from these: they are exact sums of hours.
CANDLE_SECONDS = 3600
CANDLE_COLUMNS = ("t", "open", "high", "low", "close", "quantity", "gold", "trades")
CANDLE_REBUILD_DAYS = 9


def bars_from_fills(fills):
    """[(epoch_seconds, price, quantity)] -> hourly [t, open, high, low, close, qty, gold, n]."""
    bars = {}
    for t, price, qty in sorted(fills, key=lambda f: f[0]):
        if not (price and price > 0 and qty and qty > 0):
            continue
        hour = int(t) - int(t) % CANDLE_SECONDS
        bar = bars.get(hour)
        if bar is None:
            bars[hour] = [hour, price, price, price, price, qty, price * qty, 1]
            continue
        bar[2] = max(bar[2], price)
        bar[3] = min(bar[3], price)
        bar[4] = price
        bar[5] += qty
        bar[6] += price * qty
        bar[7] += 1
    return [[b[0], round(b[1], 6), round(b[2], 6), round(b[3], 6), round(b[4], 6),
             round(b[5], 3), round(b[6], 2), b[7]] for _, b in sorted(bars.items())]


def candle_day(record):
    """One archived day of fills -> {item code: hourly bars}."""
    cols = {name: i for i, name in enumerate(record.get("columns", []))}
    items = record.get("items", [])
    midnight = int(parse_time(record["date"] + "T00:00:00.000Z").timestamp())
    fills = defaultdict(list)
    for row in record.get("sales", []):
        slot = row[cols["item"]]
        if not 0 <= slot < len(items):
            continue
        fills[items[slot]].append((midnight + row[cols["second_of_day"]], number(row[cols["unit_price"]]),
                                   number(row[cols["quantity"]])))
    return {code: bars_from_fills(rows) for code, rows in fills.items()}


def write_candle_days(archive_dir, now, rebuild_days=CANDLE_REBUILD_DAYS):
    """Turn archived trade days into bars: new days once, recent days every run."""
    archive_dir = Path(archive_dir)
    source, target_dir = archive_dir / "trades", archive_dir / "candles"
    if not source.exists():
        return 0
    recent = (now.date() - timedelta(days=rebuild_days)).isoformat()
    written = 0
    for path in sorted(source.glob("*.json.gz")):
        day = path.name[:10]
        target = target_dir / f"{day}.json"
        if target.exists() and day < recent:
            continue
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            record = json.load(handle)
        body = {"schema_version": SCHEMA_VERSION, "date": day, "interval_seconds": CANDLE_SECONDS,
                "columns": list(CANDLE_COLUMNS), "goods": candle_day(record)}
        existing = json.loads(target.read_text(encoding="utf-8")) if target.exists() else None
        if body != existing:
            target_dir.mkdir(parents=True, exist_ok=True)
            atomic_write(target, body)
            written += 1
    return written


def build_candles(payload, archive_dir, now):
    """Every good's hourly bars: archived days, then today's fills from the rolling cache."""
    goods = defaultdict(list)
    candle_dir = Path(archive_dir) / "candles"
    last_day = None
    for path in sorted(candle_dir.glob("*.json")) if candle_dir.exists() else []:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        last_day = record.get("date", last_day)
        for code, bars in (record.get("goods") or {}).items():
            goods[code].extend(bars)
    # Whatever the archive does not hold yet - today, and any day a failed run left out.
    after = parse_time(last_day + "T00:00:00.000Z") + timedelta(days=1) if last_day else None
    for code, row in payload["commodities"].items():
        fresh = []
        for trade in row.get("trades") or []:
            sold = parse_time(trade["sold_at"])
            if after is None or sold >= after:
                fresh.append((sold.timestamp(), number(trade["unit_price"]), number(trade["quantity"])))
        goods[code].extend(bars_from_fills(fresh))
    out = {}
    for code, row in payload["commodities"].items():
        bars = {b[0]: b for b in goods.get(code, [])}
        out[code] = {"schema_version": SCHEMA_VERSION, "item_code": code, "name": row.get("name", code),
                     "generated_at": payload["generated_at"], "interval_seconds": CANDLE_SECONDS,
                     "columns": list(CANDLE_COLUMNS), "bars": [bars[t] for t in sorted(bars)]}
    return out


def build_users(payload):
    """The id-to-name map, so a consumer can render a ledger without asking the game.

    Flat and whole rather than sharded: it is one small file, every other artifact refers
    into it, and a name is the same name whichever item it appears under.
    """
    users = payload.get("users") or {}
    return {"schema_version": SCHEMA_VERSION, "generated_at": payload["generated_at"],
            "user_count": len(users),
            "columns": ["username", "country", "fetched_at"],
            "users": {uid: [row.get("username"), row.get("country"), row.get("fetched_at")]
                      for uid, row in sorted(users.items())}}


def build_index(payload):
    return {"schema_version": SCHEMA_VERSION, "generated_at": payload["generated_at"],
            "updated_at": payload["updated_at"], "status": payload["status"],
            "source": payload["source"], "policy": payload["policy"], "health": payload["health"],
            "user_count": len(payload.get("users") or {}),
            "commodities": {code: {"price": row.get("price"), "status": row["status"],
                                   "name": row["name"],
                                   "trade_count": row.get("trade_count", 0),
                                   "best_bid": (row.get("order_book") or {}).get("best_bid"),
                                   "best_ask": (row.get("order_book") or {}).get("best_ask")}
                            for code, row in payload["commodities"].items()},
            "items": {code: {"status": row["status"], "transaction_count": row["transaction_count"],
                             "roll_count": len(row["rolls"]), "last_success_at": row["last_success_at"]}
                      for code, row in payload["categories"].items()}}


def build_commodities(payload, trend=None):
    """Full order books for the input commodities, fetched on demand rather than on load.

    A crafting cost is what the book actually charges for the quantity being bought, not the
    best ask repeated, so a consumer needs the depth to walk it.
    """
    moves = (trend or {}).get("goods", {})
    return {"schema_version": SCHEMA_VERSION, "generated_at": payload["generated_at"],
            "status": payload["status"], "trend": {k: v for k, v in (trend or {}).items() if k != "goods"},
            "commodities": {code: {"item_code": code, "name": row["name"], "status": row["status"],
                                   "trend": moves.get(code),
                                   "price": row.get("price"),
                                   "price_fetched_at": row.get("price_fetched_at"),
                                   "book_fetched_at": row.get("book_fetched_at"),
                                   "order_book": {key: value
                                                  for key, value in (row.get("order_book") or {}).items()
                                                  if key != "raw"}}
                            for code, row in payload["commodities"].items()}}


def build_archive(payload, now):
    """Group retained sales into whole UTC days. Today is still accumulating and is skipped,
    so a day file is written once and then never changes again."""
    today = now.date()
    days = defaultdict(list)
    for code, category in payload["categories"].items():
        for stored in category["transactions"]:
            day = parse_time(stored["sold_at"]).date()
            if day < today:
                days[day.isoformat()].append({**stored, "item_code": code})
    for rows in days.values():
        rows.sort(key=lambda row: (row["sold_at"], row["id"]))
    return days


def book_ladder(order_book):
    """Both sides of a book as [price, quantity] rungs, best first, aggregated by price."""
    def side(orders, best_first_high):
        levels = {}
        for order in orders or []:
            price = number(order.get("price"))
            quantity = number(order.get("quantity"))
            if price is None or quantity is None or price <= 0 or quantity <= 0:
                continue
            key = round(price, 3)
            levels[key] = levels.get(key, 0) + quantity
        return [[key, round(levels[key])] for key in sorted(levels, reverse=best_first_high)]
    return {"b": side((order_book or {}).get("buy_orders"), True),
            "a": side((order_book or {}).get("sell_orders"), False)}


def book_snapshot(payload):
    """One line of depth for every commodity that reported a book this run.

    Prices are an outcome; a book is intent, and the collector was throwing the intent away
    every fifteen minutes. Whether the support under a price is building or eroding, whether
    a wall has rested there for an hour or a week, whether a level that held last Tuesday
    holds again - none of it can be answered from a single snapshot, and none of it can be
    recovered later. So the capture starts now and the reading of it can come whenever.

    Full depth rather than the top few rungs, because the question that prompted this was how
    far down the book a buyer could reasonably rest, and that is exactly what a trimmed
    ladder throws away. It costs almost nothing to keep everything: aggregating raw orders
    into price levels turns 200 orders into about 70 rungs, so a snapshot is 1.6 KB and a
    day of them 0.15 MB, against a repository already growing 5.5 MB a day."""
    books = {}
    for code, row in (payload.get("commodities") or {}).items():
        if row.get("status") != "ok" or "order_book" not in row:
            continue
        ladder = book_ladder(row["order_book"])
        if ladder["b"] or ladder["a"]:
            books[code] = ladder
    return {"t": payload["generated_at"], **books} if books else None


def append_book_history(payload, books_dir, now):
    """One file a day of newline-delimited snapshots, appended in place.

    Newline-delimited so a run appends rather than rewriting the day, which is what keeps
    the git cost to the bytes actually added. Re-running for a timestamp already recorded
    replaces that line rather than doubling it, so a re-run is not a second sample."""
    snapshot = book_snapshot(payload)
    if snapshot is None:
        return 0
    path = Path(books_dir) / f"{now.date().isoformat()}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                if json.loads(line).get("t") == snapshot["t"]:
                    continue
            except ValueError:
                raise CollectionError("Book history file holds a line that is not JSON")
            lines.append(line)
    lines.append(json.dumps(snapshot, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
    lines.sort(key=lambda line: json.loads(line)["t"])
    atomic_text(path, "\n".join(lines) + "\n")
    return 1


def build_book_history(books_dir, now):
    """The captured ladders, trimmed to the window and depth a reader can act on.

    The capture stays whole - full depth, one file a day - because intent is unrecoverable
    and a trimmed snapshot cannot be widened later. What is served is a different question.
    A reader wants to know whether the support under the price is building or eroding and
    how long the touch has held, and the top of each side answers that, so the publication
    is cut to size and the history is not."""
    books_dir = Path(books_dir)
    if not books_dir.exists():
        return {"schema_version": SCHEMA_VERSION, "generated_at": stamp(now),
                "window_hours": BOOK_HISTORY_HOURS, "rungs": BOOK_HISTORY_RUNGS, "snapshots": []}
    cutoff = now - timedelta(hours=BOOK_HISTORY_HOURS)
    snapshots = []
    for path in sorted(books_dir.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                raise CollectionError("Book history file holds a line that is not JSON")
            if parse_time(row.get("t")) < cutoff:
                continue
            trimmed = {"t": row["t"]}
            for code, ladder in row.items():
                if code == "t" or not isinstance(ladder, dict):
                    continue
                trimmed[code] = {"b": (ladder.get("b") or [])[:BOOK_HISTORY_RUNGS],
                                 "a": (ladder.get("a") or [])[:BOOK_HISTORY_RUNGS]}
            if len(trimmed) > 1:
                snapshots.append(trimmed)
    snapshots.sort(key=lambda row: row["t"])
    return {"schema_version": SCHEMA_VERSION, "generated_at": stamp(now),
            "window_hours": BOOK_HISTORY_HOURS, "rungs": BOOK_HISTORY_RUNGS,
            "snapshots": snapshots}


def snapshot_mids(books_dir, now, oldest_hours, days=None):
    """Every captured snapshot's mid per good, newest last, back as far as asked.

    The mid rather than the last trade, and deliberately. A traded price moves with what
    happened to change hands, so a run of small buys and a run of large ones read as a
    price move when the book has not shifted at all - limestone went a whole day once with
    an unmoved book and a VWAP that wandered through it. The midpoint moves only when the
    book does, which is the question "has the price changed" actually asks.
    """
    books_dir = Path(books_dir)
    if not books_dir.exists():
        return []
    cutoff = now - timedelta(hours=oldest_hours + 1)
    out = []
    for path in sorted(books_dir.glob("*.jsonl")):
        # The files are named by date, so a day wholly before the cutoff need not be read.
        try:
            day = datetime.strptime(path.stem, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if day < cutoff - timedelta(days=1):
            continue
        # A day file is two megabytes; a month of them is not read to answer one figure.
        if days is not None and day.date() not in days:
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                raise CollectionError("Book history file holds a line that is not JSON")
            stamped = parse_time(row.get("t"))
            if stamped < cutoff or stamped > now:
                continue
            mids = {}
            for code, sides in row.items():
                if code == "t" or not isinstance(sides, dict):
                    continue
                bid = (sides.get("b") or [[None]])[0][0]
                ask = (sides.get("a") or [[None]])[0][0]
                # One-sided is not a price. Saying so beats inventing a mid from a lone side.
                if bid is None or ask is None:
                    continue
                mids[code] = (number(bid) + number(ask)) / 2
            out.append((stamped, mids))
    out.sort(key=lambda row: row[0])
    return out


def build_trend(books_dir, now):
    """How far each good's mid has moved over each window, as a percentage.

    Computed here rather than in the page because the captures on disk reach back months
    while the served history is three days: the browser cannot see far enough to answer a
    seven day question, and shipping it the whole ladder history so it could would cost
    megabytes to deliver five numbers a good.
    """
    # Only the days a window can land on, plus the last couple of hours for the price now.
    days = set()
    spans = [(now - timedelta(hours=2), now)]
    for hours in TREND_WINDOWS_HOURS:
        target, tol = now - timedelta(hours=hours), trend_tolerance(hours)
        spans.append((target - tol, target + tol))
    for start, end in spans:
        d = start.date()
        while d <= end.date():
            days.add(d)
            d += timedelta(days=1)
    series = snapshot_mids(books_dir, now, max(TREND_WINDOWS_HOURS), days)
    latest = series[-1] if series else None
    goods = {}
    for code in (latest[1] if latest else {}):
        now_mid = latest[1][code]
        windows = {}
        for hours in TREND_WINDOWS_HOURS:
            target, tolerance = now - timedelta(hours=hours), trend_tolerance(hours)
            best = None
            for stamped, mids in series:
                if code not in mids:
                    continue
                gap = abs(stamped - target)
                if gap <= tolerance and (best is None or gap < best[0]):
                    best = (gap, stamped, mids[code])
            if best is None or not best[2]:
                windows[trend_key(hours)] = None
                continue
            windows[trend_key(hours)] = {"pct": round((now_mid / best[2] - 1) * 100, 3),
                                   "from": round(best[2], 6), "at": stamp(best[1])}
        goods[code] = {"mid": round(now_mid, 6), "windows": windows}
    return {"schema_version": SCHEMA_VERSION, "generated_at": stamp(now),
            "measure": "mid", "windows_hours": [trend_key(h) for h in TREND_WINDOWS_HOURS],
            "tolerance_minutes": TREND_TOLERANCE_MINUTES,
            "snapshots_read": len(series), "goods": goods}


def publish(payload, public_dir, archive_dir, books_dir, now, gear=None):
    """Write the consumer-facing artifacts. These are served, not committed; only the
    archive is durable, which is what keeps repository growth flat."""
    public_dir, archive_dir = Path(public_dir), Path(archive_dir)
    atomic_write(public_dir / "index.json", build_index(payload))
    atomic_write(public_dir / "summary.json", build_summary(payload))
    atomic_write(public_dir / "commodities.json", build_commodities(payload, build_trend(books_dir, now)))
    atomic_write(public_dir / "books.json", build_book_history(books_dir, now))
    atomic_write(public_dir / "users.json", build_users(payload))
    atomic_write(public_dir / "flow.json", build_flow(payload, now, books_dir))
    atomic_write(public_dir / "scrap.json", build_scrap(payload, now, books_dir))
    written = 7
    for code, category in payload["categories"].items():
        atomic_write(public_dir / "prices" / f"{code}.json",
                     build_shard(code, category, payload, (gear or {}).get(code)))
        written += 1
    for code, row in payload["commodities"].items():
        atomic_write(public_dir / "trades" / f"{code}.json", build_trades(code, row, payload))
        written += 1
    for day, rows in build_archive(payload, now).items():
        target = archive_dir / f"{day}.json"
        existing = json.loads(target.read_text(encoding="utf-8")) if target.exists() else None
        merged = {row["id"]: row for row in (existing or {}).get("sales", [])}
        merged.update({row["id"]: row for row in rows})
        record = {"schema_version": SCHEMA_VERSION, "date": day, "sale_count": len(merged),
                  "sales": sorted(merged.values(), key=lambda row: (row["sold_at"], row["id"]))}
        if record != existing:
            atomic_write(target, record)
            written += 1
    written += write_trade_archive(payload, archive_dir, now)
    written += write_candle_days(archive_dir, now)
    for code, body in build_candles(payload, archive_dir, now).items():
        atomic_write(public_dir / "candles" / f"{code}.json", body)
        written += 1
    return written


GEAR_HISTORY_DAYS = 70

# What the fit may read, and what is kept on disk. The longest window a search considers is
# 60 days and the walk-forward score needs 5 more, so 70 is the read window with headroom.
# Disk keeps nearly twice that: day files are written once and never rewritten, so retention
# is the only thing bounding repository growth, and 120 days of equipment cells is a few
# megabytes that stops growing - while leaving enough history to try a longer window later
# without having already thrown the days away.
GEAR_RETAIN_DAYS = 120


def gear_day_cells(payload):
    """The retained equipment sales, bucketed by the day they sold and the roll they carry.

    A day and a roll is as fine as the fit needs, and it is what makes seventy days of this
    affordable to keep: the spread within one roll on one day is the only thing lost, and
    nothing downstream asks for it.
    """
    days = {}
    for code, category in payload.get("categories", {}).items():
        for stored in category.get("transactions", []):
            tx = unpack_transaction(stored, code)
            if not tx["eligible_for_comps"] or not tx.get("roll_key"):
                continue
            skills = (json.loads(tx["roll_key"]) or {}).get("skills") or {}
            if not skills:
                continue
            day = str(tx["sold_at"])[:10]
            days.setdefault(day, {}).setdefault(code, []).append(
                (valuation.roll_key(skills), tx["unit_price"], tx["time_to_sell_seconds"]))
    return days


def gear_recent_cells(payload, now, hours=24):
    """Each item's equipment cells over the last `hours`, the same sales gear_day_cells reads.

    A calendar day just after midnight holds a sale or two, so a window price read off today
    alone was a coin toss for the first hours of every UTC day; below valuation's
    TODAY_MIN_SALES the last 24 hours price a roll instead.
    """
    cutoff, items = now - timedelta(hours=hours), {}
    for code, category in payload.get("categories", {}).items():
        for stored in category.get("transactions", []):
            tx = unpack_transaction(stored, code)
            if not tx["eligible_for_comps"] or not tx.get("roll_key"):
                continue
            skills = (json.loads(tx["roll_key"]) or {}).get("skills") or {}
            try:
                sold = parse_time(tx["sold_at"])
            except CollectionError:
                continue
            if not skills or not cutoff < sold <= now:
                continue
            items.setdefault(code, []).append(
                (valuation.roll_key(skills), tx["unit_price"], tx["time_to_sell_seconds"]))
    return {code: valuation.aggregate(sales) for code, sales in items.items()}


def write_gear_history(payload, gear_dir, now):
    """One file a day of equipment cells, and today's is deliberately not written.

    A day still running changes on every collection, and a file rewritten hourly is a commit
    hourly. Finished days settle, so they are written once and touched again only if a late
    sale arrives inside the week the collector still retains. Today's cells are not lost -
    they are handed to the fit in memory by load_gear_history().
    """
    today, written = now.date().isoformat(), 0
    for day, items in gear_day_cells(payload).items():
        if day >= today:
            continue
        record = {"schema_version": SCHEMA_VERSION, "date": day, "items": {}}
        for code, sales in sorted(items.items()):
            cells = valuation.aggregate(sales)
            record["items"][code] = {"cells": cells, "level": valuation.day_level(cells)}
        path = Path(gear_dir) / f"{day}.json"
        existing = None
        if path.exists():
            try:
                existing = json.loads(path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                existing = None
        if existing != record:
            atomic_write(path, record)
            written += 1
    prune_gear_history(gear_dir, now)
    return written


def prune_gear_history(gear_dir, now, days=GEAR_RETAIN_DAYS):
    """Drop day files past retention, so the directory stops growing rather than creeping."""
    cutoff = (now.date() - timedelta(days=days)).isoformat()
    dropped = 0
    for path in sorted(Path(gear_dir).glob("*.json")):
        if path.stem < cutoff:
            try:
                path.unlink()
            except OSError:
                continue
            dropped += 1
    return dropped


def load_gear_history(payload, gear_dir, now, days=GEAR_HISTORY_DAYS):
    """Every item's recent days, newest included from memory rather than from disk."""
    history = {}
    paths = sorted(Path(gear_dir).glob("*.json"))[-days:] if Path(gear_dir).exists() else []
    for path in paths:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        for code, row in (record.get("items") or {}).items():
            if row.get("level"):
                history.setdefault(code, {})[record["date"]] = row
    today = now.date().isoformat()
    for code, sales in gear_day_cells(payload).get(today, {}).items():
        cells = valuation.aggregate(sales)
        level = valuation.day_level(cells)
        if level:
            history.setdefault(code, {})[today] = {"cells": cells, "level": level}
    return history


def build_gear(history, recent=None, today=None):
    """Price every roll of every item whose history can carry a fit.

    `recent` is gear_recent_cells(); with it, window prices switch from today's sales to the
    last 24 hours until today has enough of its own.
    """
    out = {}
    for code, item_history in sorted(history.items()):
        last24 = None if recent is None else recent.get(code, {})
        valued = valuation.value_item(item_history, last24=last24, today=today)
        if valued:
            out[code] = valued
    return out


def build_gear_feed(payload, gear, history):
    """Every item's fit, its per-roll prices, and the level by day.

    The rolls ride here as well as in each item's own shard, because the two readers want
    opposite things. Someone pricing one jet fetches prices/jet.json and gets its sales
    too. A page costing a craft needs six slots at once and none of the sale rows, and the
    shards for one mythic tier are over a megabyte of them. All thirty-six items' rolls are
    178 KB, so the whole valuation in one file is cheaper than six shards and answers every
    tier rather than one.
    """
    items = {}
    for code, valued in gear.items():
        series = {day: row["level"] for day, row in sorted(history.get(code, {}).items())}
        items[code] = {key: valued[key] for key in
                       ("source", "window_days", "k", "days_available", "as_of", "level",
                        "accuracy", "fit_accuracy", "window_accuracy",
                        "priced_rolls", "window_rolls", "traded_rolls", "rolls")}
        items[code]["daily_level"] = series
    return {"schema_version": SCHEMA_VERSION, "generated_at": payload["generated_at"],
            "retention_days": GEAR_HISTORY_DAYS,
            "note": "Per-roll prices. source says which method won this item's bake-off - "
                    "'window' is the roll's own recent median, 'fit' is the tuned model - "
                    "and each roll's 'from' says which priced it. last_seen_days is days "
                    "since that roll's newest sale, null if it has never traded.",
            "items": items}


SUPPLY_URL = "https://spywarera.com/economy/companies"
SUPPLY_COMPONENT = "Economy/Companies"


def fetch_supply(timeout=20.0):
    """How many companies make each good, read from a published census rather than counted.

    Counting it ourselves is closed off and not by a little. company.getCompanies takes no
    filter and answers ten bare ids a page; the two counting procedures refuse this key
    outright; and an id says nothing about what it produces, so the real cost is one read
    per company. A sample of a thousand took eight and a half minutes and bought an
    estimate. The census is published elsewhere - a hundred and five thousand producing
    companies, thirty days of history per good - and it does it in one request of seven
    kilobytes, from the same public API we would have been calling.

    Their page is Inertia with deferred props, which means the numbers are not in the HTML
    at all: they arrive in a second request the page makes for itself, as JSON. Asking for
    that directly is the lightest thing we can do to them - no markup to parse, nothing to
    break when they restyle a table, and one hit a run rather than one a viewer, which is
    why this lives in the collector and not in the page.

    The version hash pins the deploy. When they ship, the server answers 409 and names the
    new one, so the retry reads it from the header and asks again. Any failure returns None
    and the run carries on: this is a courtesy feed, never a dependency.
    """
    def ask(version):
        headers = {"Accept": "application/json", "X-Inertia": "true",
                   "X-Inertia-Partial-Component": SUPPLY_COMPONENT,
                   "X-Inertia-Partial-Data": "rows,trend",
                   "User-Agent": "warera-case1-collector/1.0 (once per run)"}
        if version:
            headers["X-Inertia-Version"] = version
        request = Request(SUPPLY_URL, headers=headers)
        with build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8")), None

    try:
        try:
            body, _ = ask(None)
        except HTTPError as exc:
            if exc.code != 409:
                raise
            body, _ = ask(exc.headers.get("X-Inertia-Location") and None or
                          exc.headers.get("X-Inertia-Version"))
        props = (body or {}).get("props") or {}
        rows = props.get("rows") or []
        if not isinstance(rows, list) or not rows:
            return None
        # Their thirty day series is the economy as a whole, not one line per good, so it
        # cannot say which goods are filling up. That part we keep ourselves: the census is
        # read every run anyway, so storing one point a day per good costs nothing and in a
        # week it answers the question their chart cannot.
        trend = props.get("trend") or {}
        whole = None
        for row in (trend.get("goods") or []):
            if isinstance(row, dict) and row.get("code") == "all":
                whole = {"labels": trend.get("labels") or [],
                         "companies": row.get("companies"),
                         "producing": row.get("producing")}
        goods = {}
        for row in rows:
            code = row.get("code")
            if not code:
                continue
            producing = number(row.get("producingCompanies"))
            goods[code] = {
                "producing": producing,
                "disabled": number(row.get("disabledCompanies")),
                "total": number(row.get("totalCompanies")),
                "units_per_day": number(row.get("unitsPerDay")),
                "production_points": number(row.get("ppPerUnit")),
                "profit_per_point": number(row.get("profitPerPp")),
            }
        if not goods:
            return None
        total = sum(g["producing"] or 0 for g in goods.values())
        for code, g in goods.items():
            g["share_pct"] = round((g["producing"] or 0) / total * 100, 2) if total else None
            g.pop("history", None)
        return {"schema_version": SCHEMA_VERSION,
                "fetched_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "producing_total": total,
                "whole_economy": whole,
                "goods": goods}
    except (HTTPError, URLError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"Supply feed unavailable ({str(exc)[:60]}); publishing without it.", flush=True)
        return None


SUPPLY_HISTORY_DAYS = 60
ACTIVITY_URL = "https://spywarera.com/"
ACTIVITY_MINUTES = 60
FLOW_DAYS = 14


def fetch_activity(timeout=20.0):
    """The game's daily fighting: {"damage": [{day, total}], "pills": [{day, total}]} - damage dealt
    and pills taken per UTC day, from the same census's front page (its deferred props, as
    fetch_supply reads them). Damage is the nearest thing to a demand line for food and ammo, whose
    use is logged nowhere; pills taken is cocain's use outright. None on any failure."""
    def ask(version):
        headers = {"Accept": "application/json", "X-Inertia": "true",
                   "X-Inertia-Partial-Component": "Welcome",
                   "X-Inertia-Partial-Data": "pillsPerDay,damagePerDay",
                   "User-Agent": "warera-case1-collector/1.0 (once an hour)"}
        if version:
            headers["X-Inertia-Version"] = version
        with build_opener(NoRedirect()).open(Request(ACTIVITY_URL, headers=headers), timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    try:
        try:
            body = ask(None)
        except HTTPError as exc:
            if exc.code != 409:
                raise
            body = ask(exc.headers.get("X-Inertia-Version"))
        props = (body or {}).get("props") or {}

        def days(key):
            out = []
            for row in ((props.get(key) or {}).get("days") or [])[-SUPPLY_HISTORY_DAYS:]:
                if isinstance(row, dict) and row.get("date") and number(row.get("total")) is not None:
                    out.append({"day": str(row["date"])[:10], "total": number(row["total"])})
            return out
        got = {"damage": days("damagePerDay"), "pills": days("pillsPerDay")}
        return got if got["damage"] or got["pills"] else None
    except (HTTPError, URLError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"Activity feed unavailable ({str(exc)[:60]}); keeping the last.", flush=True)
        return None


def activity(previous, now, fetch=fetch_activity):
    """The kept activity, read again when over ACTIVITY_MINUTES old: {"fetched_at", "damage", "pills"}."""
    kept = (previous or {}).get("activity") or {}
    try:
        age = now - datetime.fromisoformat(str(kept.get("fetched_at")).replace("Z", "+00:00"))
    except ValueError:
        age = None
    if age is not None and age < timedelta(minutes=ACTIVITY_MINUTES):
        return kept
    got = fetch()
    if not got:
        return kept or None
    got["fetched_at"] = now.isoformat()
    return got


def _week_pct(series, key, today):
    """A daily series' change over the last finished week: (yesterday's point, % against the
    newest day 7 to 10 days before it), the series [{day, key}] oldest first; % None if no base."""
    done = [p for p in series if p.get(key) is not None and date.fromisoformat(p["day"]) < today]
    if not done:
        return None, None
    last, end = done[-1], date.fromisoformat(done[-1]["day"])
    old = [p for p in done if 7 <= (end - date.fromisoformat(p["day"])).days <= 10]
    base = old[-1][key] if old else None
    return last, (round((last[key] - base) / base * 100, 1) if base else None)


def flows(archive_dir, today):
    """What the game's own log says went in and out, per finished UTC day for FLOW_DAYS:
    scraps made by dismantling and used by crafting, Case I and II opened, and steel into gear
    crafts (by the recipe, from what was crafted). From the cases archive the collector keeps.
    {"daily": [{day, scraps_in, scraps_out, case1, case2, steel}], "scraps": {...}, "case1": {...},
    "case2": {...}, "steel": {...}}: each the last finished day's figures and their week's change."""
    import cases
    store = Path(archive_dir) / "cases"
    try:
        state = json.loads((store / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    daily = []
    for back in range(FLOW_DAYS, 0, -1):
        day = (today - timedelta(days=back)).isoformat()
        if not (store / f"{day}.json.gz").exists():
            continue
        d = cases._load_day(store, day)
        cover = {k: read_share(state, k, day) for k in ("dis", "craft", "case1", "case2")}

        def whole(value, stream):
            """A day's figure, scaled up for the stretches of it the log could not be read."""
            share = cover[stream]
            return round(value / share) if value and share >= MIN_COVER else None
        opened = {c: sum(sum(r.values()) for r in (d.get("open") or {}).get(c, {}).values()) for c in ("case1", "case2")}
        crafted = {code: v[0] for code, v in (d.get("craft") or {}).items()}
        row = {"day": day,
               "scraps_in": whole(sum(v[1] for v in (d.get("dis") or {}).values()), "dis"),
               "scraps_out": whole(sum(v[1] for v in (d.get("craft") or {}).values()), "craft"),
               "case1": whole(opened["case1"], "case1"), "case2": whole(opened["case2"], "case2"),
               "steel": whole(cases.steel_used(crafted)[0], "craft") if crafted else None,
               "read": {k: round(v, 3) for k, v in cover.items()}}
        if any(row[k] is not None for k in ("scraps_in", "scraps_out", "case1", "case2")):
            daily.append(row)
    out = {"daily": daily}
    both = [p for p in daily if p["scraps_in"] is not None and p["scraps_out"] is not None]
    last, made_pct = _week_pct(both, "scraps_in", today)
    if last:
        _, used_pct = _week_pct(both, "scraps_out", today)
        week = [p for p in both if (date.fromisoformat(last["day"]) - date.fromisoformat(p["day"])).days < 7]
        out["scraps"] = {"day": last["day"], "made": last["scraps_in"], "used": last["scraps_out"],
                         "net": last["scraps_in"] - last["scraps_out"], "made_pct": made_pct, "used_pct": used_pct,
                         "week_net": sum(p["scraps_in"] - p["scraps_out"] for p in week), "week_days": len(week),
                         "read": min(last["read"]["dis"], last["read"]["craft"])}
    for case in ("case1", "case2", "steel"):
        last, pct = _week_pct(daily, case, today)
        if last:
            out[case] = {"day": last["day"], "used": last[case], "used_pct": pct}
    return out


MIN_COVER = 0.5


def read_share(state, stream, day):
    """The share of a UTC day a cases stream was read for: from when reading began ("since"),
    less the stretches recorded as gaps and those still open, each clipped to the day."""
    start = datetime.fromisoformat(day + "T00:00:00+00:00")
    end = start + timedelta(days=1)

    def at(v):
        # A stretch still open is bounded by the cases stream's markers ({"at": iso, "ids": [...]}),
        # not bare times.
        if isinstance(v, dict):
            v = v.get("at")
        return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    lost = []
    if state.get("since"):
        lost.append((start, min(end, at(state["since"]))))
    for row in state.get("gaps") or []:
        if isinstance(row, list) and len(row) == 3 and row[0] == stream:
            lost.append((at(row[1]), at(row[2])))
    for row in state.get("open") or []:
        if isinstance(row, dict) and row.get("stream") == stream and row.get("from") and row.get("stop"):
            a, b = sorted((at(row["from"]), at(row["stop"])))
            lost.append((a, b))
    lost = sorted((max(a, start), min(b, end)) for a, b in lost if b > start and a < end)
    missing, edge = 0.0, start
    for a, b in lost:                             # merged, so overlaps count once
        a = max(a, edge)
        if b > a:
            missing += (b - a).total_seconds()
            edge = b
    return max(0.0, 1 - missing / 86400)


def kept_by_buyers(archive_dir, today, days=7):
    """Where each good's market volume ended up over the last `days` finished UTC days, net of
    flipping: {code: {"traded", "kept", "flipped", "groups_pct", "days"}}, units a day.
    Per player over the whole window, what they bought beyond what they sold is "kept" - it went
    to someone who did not sell it back, to use or to hold - and what they both bought and sold
    is "flipped". A side traded for a country or a military unit is not a player's, so those
    fills count only in "traded" and in "groups_pct", their share of it. From the archived trades
    (finished days only), divided by the days the archive actually has."""
    import traders
    store = Path(archive_dir) / "trades"
    have = [(today - timedelta(days=back)).isoformat() for back in range(days, 0, -1)]
    have = [d for d in have if (store / f"{d}.json.gz").exists()]
    if not have:
        return {}
    start = datetime.fromisoformat(have[0] + "T00:00:00+00:00").timestamp()
    end = datetime.fromisoformat(today.isoformat() + "T00:00:00+00:00").timestamp()
    now = datetime.fromisoformat(today.isoformat() + "T00:00:00+00:00")
    traded, groups = defaultdict(float), defaultdict(float)
    sides = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0]))
    for t, good, _, qty, seller, buyer in traders.load_fills(archive_dir, {"commodities": {}}, now, days=days):
        if not start <= t < end:
            continue
        traded[good] += qty
        if seller is None or buyer is None:
            groups[good] += qty
        if buyer is not None:
            sides[good][buyer][0] += qty
        if seller is not None:
            sides[good][seller][1] += qty
    n = len(have)
    out = {}
    for good, total in traded.items():
        per = sides[good].values()
        out[good] = {"traded": round(total / n, 1),
                     "kept": round(sum(max(0.0, b - s) for b, s in per) / n, 1),
                     "flipped": round(sum(min(b, s) for b, s in per) / n, 1),
                     "groups_pct": round(groups[good] / total * 100, 1) if total else None,
                     "days": n, "to": have[-1]}
    return out


def market_flow(previous, archive_dir, today):
    """kept_by_buyers, worked out once a day and kept in the supply file between runs."""
    kept = (previous or {}).get("market_flow") or {}
    if kept.get("day") == today.isoformat() and kept.get("goods"):
        return kept
    goods = kept_by_buyers(archive_dir, today)
    return {"day": today.isoformat(), "goods": goods} if goods else kept


def uses(goods, recipes, act, flow, today):
    """Each good's use a day, where anything records it: {code: {"units", "how", "net"}}.
    A raw good is used by refining - the units a day of every good made from it, times the input
    its recipe takes, so it assumes refiners make what the census says. Cocain is the pills taken
    yesterday. Steel's known use is gear crafts only (construction is logged nowhere), so it gets
    no net. "net" is made less used: positive, stock is building; negative, it is being drawn."""
    out = {}
    for code, recipe in (recipes or {}).items():
        made = (goods.get(code) or {}).get("units_per_day")
        for raw, qty in (recipe.get("needs") or {}).items():
            if made is not None and raw in goods:
                u = out.setdefault(raw, {"units": 0.0, "how": "refined", "into": []})
                u["units"] += qty * made
                u["into"].append(code)
    last, _ = _week_pct((act or {}).get("pills") or [], "total", today)
    if last and "cocain" in goods:
        out["cocain"] = {"units": last["total"], "how": "pills taken", "day": last["day"]}
    steel = (flow or {}).get("steel")
    if steel and steel.get("used") and "steel" in goods:
        out["steel"] = {"units": steel["used"], "how": "gear crafts", "day": steel["day"], "partial": True}
    for code, u in out.items():
        made = goods[code].get("units_per_day")
        u["units"] = round(u["units"], 1)
        u["net"] = None if u.get("partial") or made is None else round(made - u["units"], 1)
    return out


def day_point(kept, day, producing, units):
    """A good's point for one UTC day: the average of every reading taken that day ("n" readings
    of producing companies, "nu" of units). Producing companies swing through the day, so one
    reading - the last, say - says as much about the hour as the day. A figure kept before
    averaging began counts as a single reading."""
    kept = kept or {}
    point = {"day": day}
    for key, count, new in (("producing", "n", producing), ("units", "nu", units)):
        old = kept.get(key)
        k = kept.get(count, 1) if old is not None else 0
        if new is None:
            point[key], point[count] = old, k
        else:
            point[key] = new if not k else round((old * k + new) / (k + 1), 1)
            point[count] = k + 1
    return point


def supply_week(series, today):
    """How a good's supply moved over the last finished week: {"from": day, "to": day,
    "producing_pct", "units_pct"}. Today is still being read, so the week ends yesterday and is
    compared with the newest day 7 to 10 days before that (a missed day still counts), both as
    whole-day averages, in percent; None where either end is missing (units per day are kept
    from 8 Dec 2026)."""
    done = [p for p in series if date.fromisoformat(p["day"]) < today]
    last = done[-1] if done else None
    if not last:
        return None
    end = date.fromisoformat(last["day"])
    old = [p for p in done if 7 <= (end - date.fromisoformat(p["day"])).days <= 10]
    if not old:
        return None
    base = old[-1]

    def pct(key):
        a, b = base.get(key), last.get(key)
        return round((b - a) / a * 100, 1) if a and b is not None else None
    return {"from": base["day"], "to": last["day"], "producing_pct": pct("producing"), "units_pct": pct("units")}


def supply_market(public_dir, code, now):
    """What the market did with a good over the last finished week, from its hourly candles
    (written earlier in the run): {"price_pct": yesterday's VWAP (a UTC day) against the day a
    week before it, "market_units_day": units sold a day over the 7 days to yesterday}. Empty
    when there are no candles."""
    try:
        body = json.loads((Path(public_dir) / "candles" / f"{code}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    ix = {c: i for i, c in enumerate(body.get("columns") or [])}
    if not {"t", "quantity", "gold"} <= ix.keys():
        return {}
    end = datetime(now.year, now.month, now.day, tzinfo=timezone.utc).timestamp()   # today's midnight

    def window(a, b):
        q = g = 0.0
        for bar in body.get("bars") or []:
            if a <= bar[ix["t"]] < b:
                q += bar[ix["quantity"]] or 0
                g += bar[ix["gold"]] or 0
        return q, g
    q1, g1 = window(end - 86400, end)
    q0, g0 = window(end - 8 * 86400, end - 7 * 86400)
    qw, _ = window(end - 7 * 86400, end)
    out = {"market_units_day": round(qw / 7, 1)}
    if q1 and q0 and g0:
        out["price_pct"] = round(((g1 / q1) / (g0 / q0) - 1) * 100, 1)
    return out


RECIPE_HOURS = 24


def game_recipes(call, data_dir, now):
    """Each producible good's production points and inputs, from the game's config, read at most
    once a day (data/recipes.json): {code: {"type": raw|product, "points": n, "needs": {code: qty}}}.
    For gold per production point and the refining chains (wood into bread, lead into ammo)."""
    store = Path(data_dir) / "recipes.json"
    try:
        kept = json.loads(store.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        kept = None
    fresh = kept and kept.get("fetched_at") and \
        now - datetime.fromisoformat(kept["fetched_at"].replace("Z", "+00:00")) < timedelta(hours=RECIPE_HOURS)
    if fresh or call is None:
        return (kept or {}).get("items") or {}
    try:
        cfg = call("gameConfig.getGameConfig", None) or {}
        items = {}
        for code, it in (cfg.get("items") or {}).items():
            if not isinstance(it, dict) or it.get("productionPoints") is None or it.get("type") not in ("raw", "product"):
                continue
            needs = {k: number(v) for k, v in (it.get("productionNeeds") or {}).items()}
            items[code] = {"type": it["type"], "points": number(it["productionPoints"]), "needs": needs}
        if items:
            atomic_write(store, {"fetched_at": now.isoformat(), "items": items})
            return items
    except Exception as exc:  # a courtesy: the last good copy, or none
        print(f"Recipes unavailable ({str(exc)[:60]}).", flush=True)
    return (kept or {}).get("items") or {}


def write_supply(public_dir, data_dir, now, call=None, archive_dir=None, fetch_activity_=None):
    """Publish the census, carrying forward one point a day per good.

    Their numbers are today's. The question a producer asks is which way a good is going,
    and that only exists if somebody writes it down - so each run stamps the day's count
    per good into the file it is about to replace, and sixty days of it ride along at a
    few kilobytes. A failed fetch leaves yesterday's file where it is rather than blanking
    a history that cannot be recovered.
    """
    # public/ is rebuilt from nothing every run and never committed, so a history kept
    # there would be one day long for ever. The series lives beside the archive, which is
    # committed, and a copy of the whole thing is served.
    public_dir, store = Path(public_dir), Path(data_dir) / "supply.json"
    previous = None
    if store.exists():
        try:
            previous = json.loads(store.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            previous = None
    supply = fetch_supply()
    if not supply:
        return 0
    day = now.date().isoformat()
    kept = (previous or {}).get("daily") or {}
    for code, row in supply["goods"].items():
        points = {point["day"]: point for point in kept.get(code, []) if isinstance(point, dict)}
        points[day] = day_point(points.get(day), day, row["producing"], row["units_per_day"])
        series = sorted(points.values(), key=lambda point: point["day"])[-SUPPLY_HISTORY_DAYS:]
        kept[code] = series
        first = series[0]["producing"] if series else None
        row["since"] = series[0]["day"] if series else None
        row["change"] = (row["producing"] - first) if (first is not None and row["producing"] is not None) else None
        row["week"] = supply_week(series, now.date())
        row.update(supply_market(public_dir, code, now))
    supply["daily"] = kept
    supply["recipes"] = game_recipes(call, data_dir, now)
    act = activity(previous, now, **({"fetch": fetch_activity_} if fetch_activity_ else {}))
    if act:
        supply["activity"] = act
        for key in ("damage", "pills"):
            last, pct = _week_pct(act.get(key) or [], "total", now.date())
            if last:
                supply.setdefault("demand", {})[key] = {"day": last["day"], "total": last["total"], "pct": pct}
    flow = flows(archive_dir, now.date()) if archive_dir else {}
    if flow:
        for code in ("scraps", "case1", "case2"):
            if code in flow:
                flow[code].update(supply_market(public_dir, code, now))
        supply["flows"] = flow
    for code, use in uses(supply["goods"], supply["recipes"], act, flow, now.date()).items():
        supply["goods"][code]["use"] = use
    mf = market_flow(previous, archive_dir, now.date()) if archive_dir else {}
    if mf:
        supply["market_flow"] = mf
        for code, m in (mf.get("goods") or {}).items():
            if code in supply["goods"]:
                supply["goods"][code]["market"] = m
            elif code in (supply.get("flows") or {}):
                supply["flows"][code]["market"] = m
    atomic_write(store, supply)
    atomic_write(public_dir / "supply.json", supply)
    return 1


def atomic_write(path, payload):
    atomic_text(path, json.dumps(payload, ensure_ascii=False, allow_nan=False,
                                 separators=(",", ":")) + "\n")


def atomic_text(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_name = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False) as handle:
            temp_name = handle.name
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    finally:
        if temp_name and os.path.exists(temp_name):
            os.unlink(temp_name)


def summaries_match(actual, expected):
    """Allow only tiny platform math differences in derived floating summaries."""
    if isinstance(actual, dict) and isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(summaries_match(actual[k], expected[k]) for k in actual)
    if isinstance(actual, float) or isinstance(expected, float):
        return number(actual) is not None and number(expected) is not None and math.isclose(actual, expected, rel_tol=1e-12, abs_tol=1e-12)
    return actual == expected


def migrate(payload):
    """Upgrade an older cache in place so a format change never forces a full refetch.

    Schema 1 stored `raw`, `equipment` and `exact_roll` alongside the fields they duplicated.
    Every primitive field schema 2 needs is already present, so each record re-derives locally.

    Schema 7 adds woodenCase, which the game introduced after the list was written. The
    version has to move for it: validate() checks the commodity set exactly, so a cache
    written before the code existed is short a row and gets rejected on load unless a
    migration seeds it.

    Every version since has changed what aggregate() returns - schema 3 dropped sales off
    long-standing listings, schema 4 added the retained window, schema 5 stopped letting the
    staleness filter censor the time to sell. Schema 6 widened COMMODITIES from three codes
    to every tradeable one, which validate() checks as a set, so a cache written before it
    is short twenty rows and gets rejected on load - the collector refusing to run at all
    rather than collecting the twenty it is missing. The absent codes are seeded empty here
    and the next run fills them. validate() recomputes those
    summaries as a tamper check, so any change to aggregate() leaves older caches failing it,
    and the collector rejects its own cache on load and cannot run at all. That is not a
    special case to handle once: it is what every future change to aggregate() will do. So
    the summaries are always rebuilt from the retained rows, which no such change touches,
    rather than the retention window being refetched.
    """
    payload.setdefault("users", {})
    version = payload.get("schema_version")
    if version == SCHEMA_VERSION:
        return payload
    if version not in range(1, SCHEMA_VERSION):
        raise CollectionError(f"Cannot migrate cache schema version {version!r}")
    if version == 1:
        for category in payload.get("categories", {}).values():
            category["transactions"] = [pack_transaction(tx) for tx in category.get("transactions", [])]
    # Codes the cache has never seen. Seeded rather than fetched: a migration must not make
    # network calls, and one run's gap is what the next run is for.
    for code, name in COMMODITIES.items():
        payload.setdefault("commodities", {}).setdefault(
            code, {"item_code": code, "name": name, "status": "error",
                   "errors": ["never collected"], "attempted_at": payload.get("generated_at"),
                   "last_success_at": None, "trades": [], "trade_count": 0,
                   "trades_status": "error"})
    generated_at = payload.get("generated_at")
    if generated_at:
        now = parse_time(generated_at)
        for code, category in payload.get("categories", {}).items():
            rows = [unpack_transaction(row, code) for row in category.get("transactions", [])]
            category["rolls"] = aggregate(rows, now)
            category["price_shape"] = price_shape(rows, now)
    payload["schema_version"] = SCHEMA_VERSION
    print(f"Migrated cache from schema {version} to {SCHEMA_VERSION}", flush=True)
    return payload


def validate(payload, require_healthy=False, current_time=None):
    expected = {row["item_code"] for row in categories()}
    if payload.get("schema_version") != SCHEMA_VERSION or set(payload.get("categories", {})) != expected:
        raise CollectionError("Invalid schema version or incomplete category manifest")
    now = parse_time(payload.get("generated_at"))
    cutoff = now - timedelta(hours=RETENTION_HOURS)
    seen = set()
    for code, category in payload["categories"].items():
        stored = category["transactions"]
        if category["transaction_count"] != len(stored):
            raise CollectionError("Transaction count mismatch")
        rows = []
        for row in stored:
            if set(row) - set(STORED_FIELDS):
                raise CollectionError("Stored transaction carries unexpected fields")
            if row["id"] in seen or not cutoff <= parse_time(row["sold_at"]) <= now:
                raise CollectionError("Duplicate, misplaced, or expired transaction")
            seen.add(row["id"])
            rows.append(unpack_transaction(row, code))
        if category["quality_issue_count"] != sum(bool(tx["quality_issues"]) for tx in rows):
            raise CollectionError("Quality issue count does not match the retained transactions")
        if not summaries_match(aggregate(rows, now), category["rolls"]):
            raise CollectionError("Roll summaries do not match retained transactions")
    if set(payload.get("commodities", {})) != set(COMMODITIES):
        raise CollectionError("Missing commodity coverage")
    if require_healthy:
        if payload.get("status") != "ok" or payload.get("updated_at") != payload["generated_at"]:
            raise CollectionError("Collector is degraded; inspect health and category errors")
        if abs(((current_time or utcnow()) - now).total_seconds()) > 45 * 60:
            raise CollectionError("Output is older than 45 minutes or its clock is incorrect")
        if any(row["status"] != "ok" or not row["history_complete"] for row in payload["categories"].values()):
            raise CollectionError("Incomplete equipment history")
        # The same distinction the run's own status makes, and for the same reason: the
        # three the calculator reads have to be there, and one of the other twenty missing a
        # book on a transient error is not an unhealthy collector. This gate was written
        # when three was all of them, and kept failing the run after the status stopped.
        for code in REQUIRED_COMMODITIES:
            row = payload["commodities"].get(code) or {}
            if row.get("status") != "ok" or number(row.get("price")) is None or "order_book" not in row:
                raise CollectionError(f"Incomplete prices/order book for {code}")
    return len(seen)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "data/warera_case1_market.json")
    parser.add_argument("--gear-dir", type=Path, default=ROOT / "data/gear",
                        help="Where the daily equipment cells are kept; the valuation reads them.")
    parser.add_argument("--public-dir", type=Path, default=ROOT / "public",
                        help="Consumer-facing index/summary/price shards; served, not committed")
    parser.add_argument("--books-dir", type=Path, default=ROOT / "data/books",
                        help="Where the daily order-book history is appended.")
    # No default: a run that does not name it (the tests' own runs) must not write over the real one
    parser.add_argument("--crafting-ledger", type=Path, default=None,
                        help="crafting results already costed, kept between runs (collect.yml: data/crafting_ledger.json)")
    parser.add_argument("--archive-dir", type=Path, default=ROOT / "data/archive",
                        help="Write-once daily sale files; the durable history")
    parser.add_argument("--base-url", choices=(GATEWAY, OFFICIAL), default=DEFAULT_BASE_URL)
    parser.add_argument("--max-pages", type=int, default=1000)
    parser.add_argument("--max-seconds", type=int, default=600)
    parser.add_argument("--validate", action="store_true", help="Validate existing JSON without network calls")
    parser.add_argument("--require-healthy", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.max_pages < 1 or args.max_seconds < 1:
            raise CollectionError("Page and time limits must be positive")
        if args.validate:
            count = validate(migrate(json.loads(args.output.read_text(encoding="utf-8"))), args.require_healthy)
            print(f"Validated all 36 categories and {count} transactions")
            return 0
        api_key = os.environ.get("WARERA_API_KEY", "").strip()
        if not api_key:
            raise CollectionError("WARERA_API_KEY is missing. Add the repository Actions secret or set it locally. No market cache was changed.")
        previous = None
        if args.output.exists():
            previous = migrate(json.loads(args.output.read_text(encoding="utf-8")))
            validate(previous)
            # A base change used to reset history_complete, on the assumption that another
            # base might not hold the same sales. The two supported bases demonstrably do:
            # the same ids, money, quantities and timestamps on every sale held on both
            # sides. Resetting it now would be actively harmful - it sends the scan back to
            # the retention boundary, seven days of the whole game's market stream, which
            # does not fit in a run's budget, so every run would come back degraded and the
            # history would never complete. The incremental path already reaches back to
            # the last success, which is exactly the ground a base change needs to recover.
            if previous["source"]["base_url"] != args.base_url:
                print(f"Base changed to {args.base_url}; the history carries over.", flush=True)
        client = Client(args.base_url, api_key, max_seconds=args.max_seconds)
        try:  # fighters with no country yet, for the name lookups after the traders
            fighters = fighting.unnamed(args.archive_dir, (previous or {}).get("users") or {}, utcnow())
        except Exception as exc:
            print(f"Fighter names skipped: {exc}", flush=True)
            fighters = []
        output = collect(client, previous, max_pages=args.max_pages, fighters=fighters)
        validate(output)
        atomic_write(args.output, output)
        # The snapshot is appended before the publication reads it, so the served history
        # ends at the run that just happened rather than the one before it.
        books = append_book_history(output, args.books_dir, parse_time(output["generated_at"]))
        when = parse_time(output["generated_at"])
        # Equipment valuation runs off its own history rather than the week the collector
        # retains, because a jet wants sixty days of it and mythic gloves want one.
        days = write_gear_history(output, args.gear_dir, when)
        history = load_gear_history(output, args.gear_dir, when)
        gear = build_gear(history, gear_recent_cells(output, when), when.date().isoformat())
        files = publish(output, args.public_dir, args.archive_dir, args.books_dir, when, gear)
        if gear:
            atomic_write(args.public_dir / "gear.json", build_gear_feed(output, gear, history))
            files += 1
        try:  # each piece's price level over the last few hours, for crafting on recent prices
            files += levels.write_levels(args.public_dir, output, when, gear, unpack_transaction,
                                         stale_listing, parse_time, valuation.roll_key)
        except Exception as exc:
            print(f"Recent levels skipped: {exc}", flush=True)
        files += days
        try:  # an extra page: its trouble must not cost the market feed its run
            files += write_supply(args.public_dir, args.output.parent, when,
                                  lambda proc, params: client.call(proc, params, attempts=1), args.archive_dir)
        except Exception as exc:
            print(f"Supply skipped: {exc}", flush=True)
        trade_daily, craft_daily, trade_sales, craft_hours, craft_held = {}, {}, [], {}, {}
        try:
            files += crafters.write_crafters(args.public_dir, output, when, args.archive_dir, daily=craft_daily, hours=craft_hours,
                                            ledger_file=args.crafting_ledger, gear=gear, held=craft_held)
        except Exception as exc:  # extra, like the trader tables
            print(f"Crafter table skipped: {exc}", flush=True)
        try:
            files += traders.write_traders(args.public_dir, args.archive_dir, output, when, daily=trade_daily, sales=trade_sales)
        except Exception as exc:  # the trader tables are extra; the market must still publish
            print(f"Trader tables skipped: {exc}", flush=True)
        try:  # each player's and treasury's profit over 24 hours and 7 days, for the suite's top bar
            files += pnl.write_pnl(args.public_dir, args.archive_dir, output, when, trade_sales, craft_hours, craft_held)
        except Exception as exc:
            print(f"Top-bar profit skipped: {exc}", flush=True)
        try:  # profit by day and country, from what the two steps above worked out
            files += daily.write_daily(args.public_dir, output, when, trade_daily, craft_daily)
        except Exception as exc:
            print(f"Daily profit skipped: {exc}", flush=True)
        try:  # case openings, dismantles and crafts since the last run
            # up to five minutes, leaving two for what comes after
            spare = (client.deadline - time.monotonic() - 120) if getattr(client, "deadline", None) is not None else None
            files += cases.write_cases(lambda proc, params: client.call(proc, params, attempts=1),
                                       args.public_dir, args.archive_dir, output, when,
                                       budget=max(60, min(300, spare)) if spare is not None else None)
        except Exception as exc:
            print(f"Cases skipped: {exc}", flush=True)
        try:  # battle loot and gear worn out in battle, by country and day
            files += fighting.write_fighting(args.public_dir, args.archive_dir, output, when)
        except Exception as exc:
            print(f"Fighting table skipped: {exc}", flush=True)
        try:  # how resting orders fare by good (price reaching them, others stepping in front), daily
            files += reach.write_reach(args.public_dir, args.archive_dir, args.books_dir, when)
        except Exception as exc:
            print(f"Reach odds skipped: {exc}", flush=True)
        try:  # alliance names, members and logos, refreshed once a day
            files += alliances.write_alliances(lambda proc, params: client.call(proc, params, attempts=1),
                                               args.public_dir, args.archive_dir, when)
        except Exception as exc:
            print(f"Alliances skipped: {exc}", flush=True)
        try:
            files += updates.write_updates(args.public_dir, args.archive_dir, when)
        except Exception as exc:  # watching the news must never cost a run
            print(f"Update watcher skipped: {exc}", flush=True)
        try:  # resting-spot odds: daily, and at the first run after a new game version
            files += resting.write_resting(args.public_dir, args.archive_dir, args.books_dir, output, when)
        except Exception as exc:
            print(f"Resting odds skipped: {exc}", flush=True)
        try:  # how much usually sits near the best price, per good and side (thin-book alerts), daily
            files += thin.write_thin(args.public_dir, args.archive_dir, args.books_dir, output, when)
        except Exception as exc:
            print(f"Thin-book table skipped: {exc}", flush=True)
        print(f"Saved {output['health']['transaction_count']} transactions and {files} published files"
              f"{' plus a book snapshot' if books else ''}"
              f"{f'; valued {len(gear)} equipment items' if gear else ''}; status={output['status']}")
        return 0 if output["status"] == "ok" else 1
    except (CollectionError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"Collector failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
