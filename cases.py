"""Case openings, dismantles and crafts: what Case I and Case II pay out, where the gear goes
and where the scraps go.

The game logs each as a transaction: openCase (who, which case, the exact piece and its
rolls), dismantleItem (the piece and the scraps it gave) and craftItem (the piece made and
the scraps it took). About 6,000 openings, 11,000 dismantles and 900 crafts an hour, so the
raw rows are not kept: each run reads what is new since the last one, newest first, and
folds it into day totals (data/archive/cases/<day>.json.gz, committed):

  open    {case: {code: {roll: n}}}             every piece each case gave, by its rolls
  loot    {code: {roll: n}}                      every item battles dropped, by its rolls (none for goods)
  dis     {code: [pieces, scraps]}               dismantled
  craft   {code: [pieces, scraps]}               crafted (scraps only; steel by the recipe)
  craftr  {code: {roll: n}}                      the rolls crafted pieces came out with
  ocost   {case: [n, gold]}                      openings priced at the case's market price then
  players {id: {"o": {case: n}, "oh": {case: {"HH": n}}, "ov": {case: [n, gold]}, "oc": {code: n}, "d": {code: n},
                "ds": scraps, "c": {code: n}, "cs": scraps,
                "dr": {code: {roll: [n, scraps]}}, "cr": {code: {roll: n}}}}   dismantled / crafted, by rolls
               "ch": {"HH": {code: {roll: n}}}, "dh": {"HH": {code: {roll: [n, scraps]}}}
                                                 tier 4+ gear crafted / dismantled, by hour (from
                                                 7 Dec 2026), for crafting profit by craft time
               "lc": {code: n}, "lh": {"HH": {code: {roll: [n, 0]}}}
                                                 battle loot: every item, and tier 4+ gear by hour and
                                                 rolls (from 8 Dec 2026)
               "kh": {"HH": {code: {roll: [n, gold]}}}  tier 4+ gear from cases, by hour, at the case's
                                                 price then (from 7 Dec 2026), for what they still hold

A case is costed at what it was trading for when it was opened (the last market fill at or
before that moment, from the collector's own fills), whether the player bought it or it
dropped: either way that is what opening it gave up. What they actually paid for cases they
bought, and got for ones they sold, comes from their own market trades.

Toolboxes are left out. Coverage starts when this began. A run that cannot read all the way
back to the last one (time or page cap) keeps where it stopped, and it and later runs read on
from there with the time they have left (fill_gaps); only a stretch still unread after 6 hours
is recorded as a gap, rather than guessed.

A dismantle is costed at what the player paid for that very piece - the same item with the same
rolls, bought on the market in the window (from the gear sales the collector keeps) - or, for a
piece they did not buy there (their own craft, a drop, older stock), at its market value today for
its rolls; and set against the scraps it gave at today's scrap price. Only pieces logged with their
rolls (from 6 Dec 2026) and with a price are costed: dismantle_costed says how many of them.

public/cases.json, rewritten every run, values it all at today's prices: a piece at the
collector's own price for its rolls (gear.json's), a case at its market price, scraps and
steel at theirs. Nothing here can fail a run.
"""
from __future__ import annotations

import bisect
import gzip
import json
import re
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

from crafters import craft_piece

CASES = ("case1", "case2")
# The small streams first, so the two big ones (Case I openings, dismantles) cannot leave them
# without time; those two read the most pages, as between runs they often pass 6,000 rows.
STREAMS = (("case2", {"transactionType": "openCase", "itemCode": "case2"}),
           ("craft", {"transactionType": "craftItem"}),
           ("loot", {"transactionType": "battleLoot"}),
           ("case1", {"transactionType": "openCase", "itemCode": "case1"}),
           ("dis", {"transactionType": "dismantleItem"}))
PAGES = {"loot": 60, "case1": 200, "dis": 200}   # per stream, where not MAX_PAGES
PARALLEL = ("case1", "dis")                      # read side by side
LIMIT = 100
MAX_PAGES = 60            # per stream per run; ~6,000 rows, an hour of dismantles
GAP_GIVE_UP = timedelta(hours=6)   # a stretch not read on by then is left as a gap (crafting settles an hour 2 h after it)
FIRST_PAGES = 5           # a cold start reads only the last few minutes rather than backfill
BUDGET_SECONDS = 150      # unless the caller gives more (collector.py gives what the run can spare)
WINDOWS = (7, 30)
WEAPON = {"knife": 1, "gun": 2, "rifle": 3, "sniper": 4, "tank": 5, "jet": 6}
STEEL = lambda t: 2 ** (t - 1)


# A random craft of a tier: 30% a weapon, 14% each armour slot. Aiming at one slot costs twice
# the steel. The game logs neither the steel nor the aim, only the piece made.
ODDS = {"weapon": 0.30, "helmet": 0.14, "chest": 0.14, "pants": 0.14, "boots": 0.14, "gloves": 0.14}
MIN_TELL = 5              # fewer crafts of a tier than this: too few to tell aimed from random


def slot_of(code):
    if code in WEAPON:
        return "weapon"
    m = re.match(r"^([a-z]+)\d$", code or "")
    return m.group(1) if m and m.group(1) in ODDS else None


def _read_tier(slots, one):
    """(estimate, low, high, aimed) steel for one tier's crafts {slot: n}, one = random steel each."""
    n = sum(slots.values())
    if n < MIN_TELL:
        return n * 1.5 * one, n * one, n * 2 * one, 0.0
    r = sorted(slots.get(sl, 0) / q for sl, q in ODDS.items())
    rnd = min(n, (r[2] + r[3]) / 2)
    v = rnd * one + (n - rnd) * 2 * one
    return v, v, v, n - rnd


def steel_used(days):
    """(estimate, low, high, aimed) steel for a player's crafts, given as one {code: n} or a list of
    them, one per day. Per tier, the slots nobody aims at fill only from random crafts, at their
    odds, so the random crafts are about the median of count/odds over the six slots (an aimed slot
    only adds to its own count); the rest were aimed, at twice the steel. Each day is read on its
    own - an aimed run is usually a burst, and a week pooled blurs it into the random crafts around
    it - and days with under MIN_TELL crafts of a tier are read together. Still under MIN_TELL: a
    range, all random to all aimed, the estimate halfway."""
    if isinstance(days, dict):
        days = [days]
    est = lo = hi = aimed = 0.0
    per = defaultdict(list)                       # tier -> [{slot: n} per day]
    for crafts in days:
        by = defaultdict(lambda: defaultdict(int))
        for code, n in (crafts or {}).items():
            t, sl = tier_of(code), slot_of(code)
            if t and sl:
                by[t][sl] += n
            else:                                 # not a gear slot: as a random craft
                v = STEEL(t or 1) * n; est += v; lo += v; hi += v
        for t, slots in by.items():
            per[t].append(slots)
    for t, groups in per.items():
        small = defaultdict(int)
        for slots in groups:
            if sum(slots.values()) >= MIN_TELL:
                e, l, h, a = _read_tier(slots, STEEL(t)); est += e; lo += l; hi += h; aimed += a
            else:
                for sl, n in slots.items():
                    small[sl] += n
        if small:
            e, l, h, a = _read_tier(small, STEEL(t)); est += e; lo += l; hi += h; aimed += a
    return round(est), round(lo), round(hi), round(aimed)


def tier_of(code):
    if code in WEAPON:
        return WEAPON[code]
    return int(code[-1]) if code and code[-1].isdigit() else None


def roll_key(skills):
    return ",".join(f"{k}={skills[k]}" for k in sorted(skills or {}))


def _ts(v):
    return datetime.fromisoformat(v.replace("Z", "+00:00"))


def _new_day():
    return {"open": {}, "dis": {}, "craft": {}, "craftr": {}, "players": {}}


def _player(day, pid):
    return day["players"].setdefault(pid, {})


def price_book(payload):
    """case -> ([epoch seconds], [unit price]) of its market fills, oldest first."""
    out = {}
    for case in CASES:
        fills = sorted((_ts(t["sold_at"]).timestamp(), float(t["unit_price"]))
                       for t in (payload or {}).get("commodities", {}).get(case, {}).get("trades") or []
                       if t.get("unit_price"))
        out[case] = ([f[0] for f in fills], [f[1] for f in fills])
    return out


def price_at(book, case, at, fallback=None):
    ts, ps = book.get(case, ([], []))
    i = bisect.bisect_right(ts, at.timestamp())
    return ps[i - 1] if i else (ps[0] if ps else fallback)


def fold(day, stream, raw, price=None):
    """One transaction into its day's totals."""
    item = raw.get("item") or {}
    code, pid = item.get("code"), raw.get("buyerId") or raw.get("sellerId")
    if stream == "loot":
        _fold_loot(day, raw, item.get("code") or raw.get("itemCode"), pid)
        return
    if not code:
        return
    if stream in CASES:
        rolls = day["open"].setdefault(stream, {}).setdefault(code, {})
        k = roll_key(item.get("skills"))
        rolls[k] = rolls.get(k, 0) + 1
        if price is not None:
            c = day.setdefault("ocost", {}).setdefault(stream, [0, 0.0]); c[0] += 1; c[1] += price
        if pid:
            p = _player(day, pid)
            p.setdefault("o", {})[stream] = p.get("o", {}).get(stream, 0) + 1
            if price is not None:
                v = p.setdefault("ov", {}).setdefault(stream, [0, 0.0]); v[0] += 1; v[1] += price
            p.setdefault("oc", {})[code] = p.get("oc", {}).get(code, 0) + 1
            hr = str(raw.get("createdAt") or "")[11:13]           # the hour, so trading profit can take
            if hr.isdigit():                                      # openings off case buys in order
                h = p.setdefault("oh", {}).setdefault(stream, {}); h[hr] = h.get(hr, 0) + 1
                if craft_piece(code)[0]:                          # tier 4+ gear, by hour and rolls, at the
                    k = p.setdefault("kh", {}).setdefault(hr, {}).setdefault(code, {}).setdefault(roll_key(item.get("skills")), [0, 0.0])
                    k[0] += 1; k[1] += price or 0.0               # case's price: what they still hold
        return
    scraps = float(raw.get("quantity") or 0) if raw.get("itemCode") == "scraps" else 0.0
    key, pk, sk = ("dis", "d", "ds") if stream == "dis" else ("craft", "c", "cs")
    a = day[key].setdefault(code, [0, 0.0])
    a[0] += 1; a[1] += scraps
    if key == "craft":
        r = day.setdefault("craftr", {}).setdefault(code, {})
        k = roll_key(item.get("skills")); r[k] = r.get(k, 0) + 1
    if pid:
        p = _player(day, pid)
        p.setdefault(pk, {})[code] = p.get(pk, {}).get(code, 0) + 1
        p[sk] = p.get(sk, 0.0) + scraps
        r, k = p.setdefault(pk + "r", {}).setdefault(code, {}), roll_key(item.get("skills"))   # which piece it was
        if key == "dis":
            a = r.setdefault(k, [0, 0.0]); a[0] += 1; a[1] += scraps
        else:
            r[k] = r.get(k, 0) + 1
        hr = str(raw.get("createdAt") or "")[11:13]
        if craft_piece(code)[0] and hr.isdigit():                 # by hour: crafting profit by craft time
            h = p.setdefault(pk + "h", {}).setdefault(hr, {}).setdefault(code, {})
            if key == "dis":
                a = h.setdefault(k, [0, 0.0]); a[0] += 1; a[1] += scraps
            else:
                h[k] = h.get(k, 0) + 1


def _fold_loot(day, raw, code, pid):
    """A battle drop: a piece of gear (with its rolls) or a quantity of a good."""
    if not code:
        return
    item = raw.get("item") or {}
    k = roll_key(item.get("skills")) if item.get("code") else ""
    n = 1 if item.get("code") else int(float(raw.get("quantity") or 1))
    g = day.setdefault("loot", {}).setdefault(code, {})
    g[k] = g.get(k, 0) + n
    if not pid:
        return
    p = _player(day, pid)
    p.setdefault("lc", {})[code] = p.get("lc", {}).get(code, 0) + n
    hr = str(raw.get("createdAt") or "")[11:13]
    if item.get("code") and craft_piece(code)[0] and hr.isdigit():   # tier 4+: what they still hold
        a = p.setdefault("lh", {}).setdefault(hr, {}).setdefault(code, {}).setdefault(k, [0, 0.0])
        a[0] += 1


def craft_shape(rows):
    """What craft rows carry beyond the piece: their top-level fields, and by tier the itemCode,
    quantity and money seen - to tell an aimed craft (twice the steel) from a random one."""
    keys, by = Counter(), defaultdict(Counter)
    for raw in rows:
        keys.update(k for k in raw if k not in ("_id", "id", "buyerId", "sellerId", "createdAt", "updatedAt"))
        t = tier_of((raw.get("item") or {}).get("code"))
        by[t][(raw.get("itemCode"), raw.get("quantity"), raw.get("money"))] += 1
    return {"fields": dict(keys), "by_tier": {t: dict(c.most_common(6)) for t, c in sorted(by.items(), key=lambda kv: str(kv[0]))}}


def tier_of(code):
    m = re.search(r"(\d)$", code or "")
    return int(m.group(1)) if m else {"knife": 1, "gun": 2, "rifle": 3, "sniper": 4, "tank": 5, "jet": 6}.get(code)


def _newer(raw, mark):
    """Whether a row is newer than a marker ({"at": iso, "ids": [...]}) or is one of its rows."""
    at, m = _ts(raw["createdAt"]), _ts(mark["at"])
    return at > m or (at == m and raw.get("_id") in set(mark.get("ids") or ()))


def _edge(rows, last=True):
    """A marker for the newest (last=False) or oldest row read: its time and every row read at it."""
    r = rows[-1] if last else rows[0]
    return {"at": r["createdAt"], "ids": [x.get("_id") for x in rows if x["createdAt"] == r["createdAt"]][:200]}


def _pages(call, params, stop, deadline, pages, cursor=None, skip=None):
    """Rows newest first from `cursor` until the first at or before `stop` (a marker; None: no
    past), leaving out those at or after `skip` (a marker: rows already read, for a cursor kept
    from an earlier run, in case the game's cursor is an offset that new rows have pushed back).
    Returns (rows, next cursor, complete)."""
    stop_at = _ts(stop["at"]) if stop and stop.get("at") else None
    seen = set((stop or {}).get("ids") or [])
    rows, complete = [], False
    for _ in range(pages):
        if time.monotonic() > deadline:
            break
        q = dict(params, limit=LIMIT)
        if cursor:
            q["cursor"] = cursor
        data = call("transaction.getPaginatedTransactions", q) or {}
        items, cursor = data.get("items") or [], data.get("nextCursor")
        done = False
        for raw in items:
            if skip and _newer(raw, skip):
                continue
            at = _ts(raw["createdAt"])
            if stop_at and (at < stop_at or raw.get("_id") in seen):
                done = True
                break
            rows.append(raw)
        if done or not cursor:
            complete = True
            break
    return rows, cursor, complete


def read_stream(call, params, last, deadline, max_pages=MAX_PAGES):
    """Rows newer than `last` ({"at": iso, "ids": [...]}), newest first, and the new marker.

    Stops at the first row at or before the last one seen. Returns (rows, marker, complete,
    cursor): cursor is where the next page would start, for filling the rest in a later run."""
    last_at = _ts(last["at"]) if last and last.get("at") else None
    rows, cursor, complete = _pages(call, params, last if last_at else None, deadline, max_pages if last_at else FIRST_PAGES)
    if not last_at:
        complete = True                       # a cold start does not claim to have a past
    if rows:
        top = _ts(rows[0]["createdAt"])
        ids = [r.get("_id") for r in rows if _ts(r["createdAt"]) >= top - timedelta(seconds=5)]
        marker = {"at": rows[0]["createdAt"], "ids": ids[:200]}
    else:
        marker = last
    return rows, marker, complete, cursor


def fill_gaps(call, state, deadline, fold_rows, now):
    """Reads on into the stretches earlier runs ran out of time for (state["open"]), newest first,
    from the cursor each one stopped at, with what is left of the run. A stretch read to its end is
    closed; one still open after GAP_GIVE_UP goes to state["gaps"] for good. Returns how many rows each stream gained."""
    params = dict(STREAMS)
    got, keep = Counter(), []
    for gap in sorted(state.get("open", []), key=lambda g: g["from"]["at"], reverse=True):
        name = gap["stream"]
        try:
            if time.monotonic() > deadline or name not in params:
                raise TimeoutError
            rows, cursor, complete = _pages(call, params[name], gap["stop"], deadline, PAGES.get(name, MAX_PAGES),
                                            cursor=gap["cursor"], skip=gap["from"])
        except TimeoutError:
            rows, cursor, complete = [], gap["cursor"], False
        except Exception:                  # a page the game would not serve: try again next run
            rows, cursor, complete = [], gap["cursor"], False
        fold_rows(name, rows)
        got[name] += len(rows)
        if complete:
            continue
        if rows:
            gap = dict(gap, cursor=cursor, **{"from": _edge(rows)})
        if cursor and _ts(gap["opened"]) > now - GAP_GIVE_UP:
            keep.append(gap)
        else:
            state["gaps"].append([name, gap["stop"]["at"], gap["from"]["at"]])
    state["open"] = keep
    return dict(got)


def _load_day(store, day):
    try:
        with gzip.open(store / f"{day}.json.gz", "rt", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return _new_day()


def _save_day(store, day, body):
    with gzip.open(store / f"{day}.json.gz", "wt", encoding="utf-8") as f:
        json.dump(body, f, separators=(",", ":"), sort_keys=True)


def collect(call, archive_dir, now, budget=BUDGET_SECONDS, payload=None):
    store = Path(archive_dir) / "cases"
    store.mkdir(parents=True, exist_ok=True)
    state_path = store / "state.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {"streams": {}, "gaps": [], "since": now.isoformat()}
    deadline = time.monotonic() + budget
    days, read = {}, {}
    book = price_book(payload)
    now_price = {c: ((payload or {}).get("commodities", {}).get(c, {}) or {}).get("price") for c in CASES}
    # Read first, fold after: the two big streams are read side by side (a page takes the game
    # about 2 s to answer and requests are spaced 0.5 s apart, so one alone leaves it idle).
    got = {}

    def fold_rows(name, rows):
        for raw in rows:
            day = raw["createdAt"][:10]
            body = days.get(day) or days.setdefault(day, _load_day(store, day))
            fold(body, name, raw, price_at(book, name, _ts(raw["createdAt"]), now_price.get(name)) if name in CASES else None)

    def one(name, params):
        last = state["streams"].get(name)
        try:
            got[name] = (last,) + read_stream(call, params, last, deadline, PAGES.get(name, MAX_PAGES))
        except Exception as exc:  # a stream the game will not serve this run: try next run
            got[name] = exc
    for name, params in STREAMS:
        if name not in PARALLEL:
            one(name, params)
    with ThreadPoolExecutor(max_workers=len(PARALLEL)) as pool:
        for name, params in STREAMS:
            if name in PARALLEL:
                pool.submit(one, name, params)
    for name, _ in STREAMS:
        if isinstance(got.get(name), Exception):
            read[name] = f"error: {got[name]}"[:120]
            continue
        last, rows, marker, complete, cursor = got[name]
        fold_rows(name, rows)
        if not complete and last and rows:   # the rest is read on in this run or later ones (fill_gaps)
            state.setdefault("open", []).append({"stream": name, "stop": last, "from": _edge(rows), "cursor": cursor,
                                                 "opened": now.isoformat()})
        state["streams"][name] = marker
        read[name] = len(rows)
    filled = fill_gaps(call, state, deadline, fold_rows, now)
    if filled:
        read["filled"] = filled
    if "backfill" not in state and time.monotonic() < deadline:
        try:
            state["backfill"] = backfill_case_rolls(call, store, days, book, now_price, now, deadline)
        except Exception as exc:
            state["backfill"] = {"error": str(exc)[:160]}
        print(f"Case rolls backfill: {state['backfill']}", flush=True)
    for day, body in days.items():
        _save_day(store, day, body)
    state["gaps"] = state["gaps"][-200:]
    state["checked_at"] = now.isoformat()
    state_path.write_text(json.dumps(state, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    return state, read


BACKFILL_DAYS = 8         # as far back as the suite's Stash shows
BACKFILL_MIN = 100        # openings in those days before a player is worth reading back
BACKFILL_PLAYERS = 10
BACKFILL_PAGES = 40       # all told, once


def _mine(rows, pid):
    return bool(rows) and all(r.get("transactionType") == "openCase" and pid in (r.get("buyerId"), r.get("sellerId")) for r in rows)


def backfill_case_rolls(call, store, days, book, now_price, now, deadline):
    """Once: the rolls of tier 4+ pieces the heaviest openers got from cases before those were kept
    per player (players.kh, from the evening of 7 Dec 2026), read back from the game's log one
    player at a time - if the log can be asked for one player's openings at all. A few dozen
    requests, then never again."""
    first = (now - timedelta(days=BACKFILL_DAYS)).date().isoformat()
    bodies, opened = {}, defaultdict(int)
    for f in sorted(store.glob("*.json.gz")):
        day = f.name[:10]
        if day < first:
            continue
        bodies[day] = days.get(day) or days.setdefault(day, _load_day(store, day))
        for pid, p in bodies[day]["players"].items():
            opened[pid] += sum((p.get("o") or {}).values())
    # an hour already has kh from when keeping them began: openings from that hour on are in
    since = {day: min([int(h) for p in b["players"].values() for h in (p.get("kh") or {})] or [24]) for day, b in bodies.items()}
    who = [pid for pid, n in sorted(opened.items(), key=lambda kv: -kv[1]) if n >= BACKFILL_MIN][:BACKFILL_PLAYERS]
    if not who:
        return {"filter": None, "players": 0}
    key = None
    for k in ("userId", "buyerId"):
        try:
            got = (call("transaction.getPaginatedTransactions", {"transactionType": "openCase", k: who[0], "limit": 5}) or {}).get("items") or []
        except Exception:
            got = []
        if _mine(got, who[0]):
            key = k
            break
    if not key:
        return {"filter": None, "players": len(who)}
    pages, added = 1, 0
    for pid in who:
        cursor = None
        while pages < BACKFILL_PAGES and time.monotonic() < deadline:
            q = {"transactionType": "openCase", key: pid, "limit": LIMIT}
            if cursor:
                q["cursor"] = cursor
            data = call("transaction.getPaginatedTransactions", q) or {}
            pages += 1
            items, cursor = data.get("items") or [], data.get("nextCursor")
            if not _mine(items, pid):
                break
            old = False
            for raw in items:
                at, day = raw["createdAt"], raw["createdAt"][:10]
                if day < first:
                    old = True
                    break
                hr, item = at[11:13], raw.get("item") or {}
                if day not in bodies or not hr.isdigit() or int(hr) >= since[day] or not craft_piece(item.get("code"))[0]:
                    continue
                case = raw.get("itemCode") if raw.get("itemCode") in CASES else "case1"
                k = _player(bodies[day], pid).setdefault("kh", {}).setdefault(hr, {}).setdefault(item["code"], {}).setdefault(roll_key(item.get("skills")), [0, 0.0])
                k[0] += 1; k[1] += price_at(book, case, _ts(at), now_price.get(case)) or 0.0
                added += 1
            if old or not cursor:
                break
    return {"filter": key, "players": len(who), "pages": pages, "pieces": added, "at": now.isoformat()}


# ---- valuing and publishing ---------------------------------------------------------------

def gear_value(gear, code, roll):
    """Today's price for a piece with these rolls: its own price if it trades, else the item's level."""
    g = (gear or {}).get(code) or {}
    r = (g.get("rolls") or {}).get(roll) or {}
    v = r.get("price") if r.get("price") is not None else g.get("level")
    return float(v) if v is not None else None


def _merge_days(store, first, last):
    tot = _new_day()
    covered = []
    for f in sorted(store.glob("*.json.gz")):
        day = f.name[:10]
        if not (first <= day <= last):
            continue
        covered.append(day)
        d = _load_day(store, day)
        for case, codes in d["open"].items():
            for code, rolls in codes.items():
                t = tot["open"].setdefault(case, {}).setdefault(code, {})
                for k, n in rolls.items():
                    t[k] = t.get(k, 0) + n
        for key in ("dis", "craft"):
            for code, (n, s) in d[key].items():
                a = tot[key].setdefault(code, [0, 0.0]); a[0] += n; a[1] += s
        for case, (n, g) in (d.get("ocost") or {}).items():
            c = tot.setdefault("ocost", {}).setdefault(case, [0, 0.0]); c[0] += n; c[1] += g
        for code, rolls in (d.get("loot") or {}).items():
            t = tot.setdefault("loot", {}).setdefault(code, {})
            for k, n in rolls.items():
                t[k] = t.get(k, 0) + n
        for code, rolls in (d.get("craftr") or {}).items():
            t = tot["craftr"].setdefault(code, {})
            for k, n in rolls.items():
                t[k] = t.get(k, 0) + n
        for pid, p in d["players"].items():
            q = tot["players"].setdefault(pid, {})
            if p.get("c"):
                q.setdefault("cday", []).append(p["c"])      # crafts day by day, to read each day's aim
            for k in ("o", "oc", "d", "c", "lc"):
                for code, n in (p.get(k) or {}).items():
                    q.setdefault(k, {})[code] = q.get(k, {}).get(code, 0) + n
            for k in ("ds", "cs"):
                q[k] = q.get(k, 0.0) + (p.get(k) or 0.0)
            for code, rolls in (p.get("dr") or {}).items():
                t = q.setdefault("dr", {}).setdefault(code, {})
                for roll, (n, sc) in rolls.items():
                    a = t.setdefault(roll, [0, 0.0]); a[0] += n; a[1] += sc
            for code, rolls in (p.get("cr") or {}).items():
                t = q.setdefault("cr", {}).setdefault(code, {})
                for roll, n in rolls.items():
                    t[roll] = t.get(roll, 0) + n
            for case, (n, g) in (p.get("ov") or {}).items():
                v = q.setdefault("ov", {}).setdefault(case, [0, 0.0]); v[0] += n; v[1] += g
    return tot, covered


def _market(fills, since):
    """Each player's own market trades in scraps and cases since `since`:
    {good: {"sold": {pid: [qty, gold]}, "bought": {pid: [qty, gold]}}}."""
    out = {g: {"sold": defaultdict(lambda: [0.0, 0.0]), "bought": defaultdict(lambda: [0.0, 0.0])}
           for g in ("scraps",) + CASES}
    t0 = since.timestamp()
    for t, good, price, qty, s, b in fills:
        if good not in out or t < t0 or (s and b and s == b):
            continue
        if s:
            a = out[good]["sold"][s]; a[0] += qty; a[1] += qty * price
        if b:
            a = out[good]["bought"][b]; a[0] += qty; a[1] += qty * price
    return out


def build(archive_dir, payload, gear, now):
    store = Path(archive_dir) / "cases"
    try:
        state = json.loads((store / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    com = payload.get("commodities", {})
    price = {c: com.get(c, {}).get("price") for c in ("case1", "case2", "scraps", "steel")}
    out = {"generated_at": now.isoformat(), "since": state.get("since"), "gaps": state.get("gaps", [])[-20:],
           "prices": price, "windows": {}}
    try:
        from traders import load_fills
        fills = [f for f in load_fills(archive_dir, payload, now, days=max(WINDOWS)) if f[1] in ("scraps",) + CASES]
    except Exception:
        fills = []
    try:
        from crafters import gear_bought
    except Exception:
        gear_bought = None
    for w in WINDOWS:
        first = (now - timedelta(days=w - 1)).date().isoformat()
        tot, covered = _merge_days(store, first, now.date().isoformat())
        try:
            bought_gear = gear_bought(archive_dir, payload, first, now) if gear_bought else {}
        except Exception:
            bought_gear = {}
        mkt = _market(fills, now - timedelta(days=w))
        sold_scr = {k: v[0] for k, v in mkt["scraps"]["sold"].items()}
        bought_scr = {k: v[0] for k, v in mkt["scraps"]["bought"].items()}
        val_cache = {}

        def value(code, roll):
            k = (code, roll)
            if k not in val_cache:
                val_cache[k] = gear_value(gear, code, roll)
            return val_cache[k]

        payouts = {}
        code_value = {}                     # average value of a piece of each code from cases
        for case, codes in tot["open"].items():
            n = sum(sum(r.values()) for r in codes.values())
            total, priced, by_tier, best = 0.0, 0, defaultdict(int), []
            items = {}
            for code, rolls in codes.items():
                cn, cv = sum(rolls.values()), 0.0
                by_tier[str(tier_of(code))] += cn
                for roll, m in rolls.items():
                    v = value(code, roll)
                    if v is not None:
                        total += v * m; priced += m; cv += v * m
                        best.append((v, code, roll, m))
                items[code] = [cn, round(cv / cn, 4) if cn else None]
                code_value[code] = cv / cn if cn else None
            best.sort(reverse=True)
            avg = total / priced if priced else None
            # each opening at the case's price when it was opened; any recorded before that was
            # kept, at today's
            cn_, cg_ = (tot.get("ocost") or {}).get(case, [0, 0.0])
            cost = (cg_ + max(0, n - cn_) * (price.get(case) or 0)) / n if n else None
            payouts[case] = {"opened": n, "priced": priced, "avg_value": avg and round(avg, 4),
                             "case_price": price.get(case) and round(price[case], 4),
                             "cost_at_opening": cost and round(cost, 4),
                             "ev": avg is not None and cost and round(avg - cost, 4) or None,
                             "by_tier": dict(by_tier), "items": items,
                             "best": [[c, r, round(v, 3), m] for v, c, r, m in best[:10]]}
        scr, stl = price.get("scraps") or 0.0, price.get("steel") or 0.0
        loot_value = {}                     # what one of each item battles dropped is worth today
        for code, rolls in (tot.get("loot") or {}).items():
            p_ = (com.get(code) or {}).get("price")
            if p_ is not None and "" in rolls:
                loot_value[code] = float(p_)
            else:
                vs = [(value(code, k), m) for k, m in rolls.items()]
                m_ = sum(m for v, m in vs if v is not None)
                loot_value[code] = sum(v * m for v, m in vs if v is not None) / m_ if m_ else None
        craft_value = {}                    # average value of a crafted piece of each code
        for code, rolls in tot["craftr"].items():
            vs = [(value(code, k), m) for k, m in rolls.items()]
            n = sum(m for v, m in vs if v is not None)
            craft_value[code] = sum(v * m for v, m in vs if v is not None) / n if n else None
        dis = {code: [n, round(s)] for code, (n, s) in tot["dis"].items()}
        craft = {code: [n, round(s), craft_value.get(code) and round(craft_value[code], 4)] for code, (n, s) in tot["craft"].items()}
        players = []
        for pid, p in tot["players"].items():
            o1, o2 = (p.get("o") or {}).get("case1", 0), (p.get("o") or {}).get("case2", 0)
            got = sum((code_value.get(c) or 0) * n for c, n in (p.get("oc") or {}).items())
            ov = p.get("ov") or {}
            cost = sum(ov.get(c, [0, 0.0])[1] + max(0, (p.get("o") or {}).get(c, 0) - ov.get(c, [0, 0.0])[0]) * (price.get(c) or 0)
                       for c in CASES)
            bq = sum(mkt[c]["bought"][pid][0] for c in CASES if pid in mkt[c]["bought"])
            bg = sum(mkt[c]["bought"][pid][1] for c in CASES if pid in mkt[c]["bought"])
            sq = sum(mkt[c]["sold"][pid][0] for c in CASES if pid in mkt[c]["sold"])
            sg = sum(mkt[c]["sold"][pid][1] for c in CASES if pid in mkt[c]["sold"])
            dn, ds = sum((p.get("d") or {}).values()), p.get("ds", 0.0)
            cn, cs = sum((p.get("c") or {}).values()), p.get("cs", 0.0)
            steel, steel_lo, steel_hi, aimed = steel_used(p.get("cday") or [p.get("c") or {}])
            made = sum((craft_value.get(c) or 0) * n for c, n in (p.get("c") or {}).items())
            mat = cs * scr + steel * stl
            # dismantles: a piece they bought on the market (same item, same rolls) at what they
            # paid; any other - their own craft, a drop, older stock - at its market value today for
            # its rolls; against its scraps. Pieces logged before rolls were kept per player, or with
            # no price, are left out of the sum (and counted, so the page can say so).
            mine, cr = bought_gear.get(pid) or {}, p.get("cr") or {}
            dcn, dbn, dpaid, dmkt, dsc, downc = 0, 0, 0.0, 0.0, 0.0, 0
            for code, rolls in (p.get("dr") or {}).items():
                for roll, (m, sc) in rolls.items():
                    mv = value(code, roll)
                    gn, gg = (mine.get(code) or {}).get(roll, (0, 0.0))
                    k = min(m, gn)
                    if mv is None and k < m:
                        continue
                    dcn += m; dsc += sc
                    if k:
                        dbn += k; dpaid += k * gg / gn
                    downc += min(m - k, (cr.get(code) or {}).get(roll, 0))
                    dmkt += (m - k) * (mv or 0.0)
            dval = dsc * scr
            lc = p.get("lc") or {}
            ln, lv = sum(lc.values()), sum(n * (loot_value.get(c) or 0.0) for c, n in lc.items())
            players.append([pid, o1, o2, round(got, 2), round(cost, 2), round(got - cost, 2) if (o1 or o2) else 0,
                            dn, round(ds), cn, round(cs), round(steel), round(made, 2), round(mat, 2),
                            round(made - mat, 2) if cn else 0,
                            round(sold_scr.get(pid, 0.0)), round(bought_scr.get(pid, 0.0)),
                            round(bq), round(bg, 2), round(sq), round(sg, 2),
                            steel_lo, steel_hi, aimed,
                            dcn, dbn, round(dpaid, 2), downc, round(dpaid + dmkt, 2), round(dval, 2), round(dval - dpaid - dmkt, 2) if dcn else 0,
                            ln, round(lv, 2)])
        players.sort(key=lambda r: (r[1] + r[2], r[6]), reverse=True)
        out["windows"][str(w)] = {
            "days": covered, "payouts": payouts, "dismantled": dis, "crafted": craft,
            "loot": {code: [sum(r.values()), v and round(v, 4)] for code, r in (tot.get("loot") or {}).items()
                     for v in [loot_value.get(code)]},
            "scraps": {"from_dismantles": round(sum(s for _, s in tot["dis"].values())),
                       "into_crafts": round(sum(s for _, s in tot["craft"].values())),
                       "sold_on_market": round(sum(sold_scr.values())), "bought_on_market": round(sum(bought_scr.values()))},
            "player_columns": ["id", "case1", "case2", "drops_value", "cases_cost", "cases_result",
                               "dismantled", "scraps_from_dismantles", "crafted", "scraps_into_crafts", "steel_into_crafts",
                               "crafted_value", "craft_materials", "craft_result", "scraps_sold", "scraps_bought",
                               "cases_bought", "cases_paid", "cases_sold", "cases_sold_for",
                               "steel_low", "steel_high", "crafts_aimed",
                               "dismantle_costed", "dismantle_bought", "dismantle_paid", "dismantle_own_crafts",
                               "dismantle_cost", "dismantle_scrap_value", "dismantle_result",
                               "loot_items", "loot_value"],
            "players": players}
    return out


def write_cases(call, public_dir, archive_dir, payload, now, gear=None, budget=None):
    state, read = collect(call, archive_dir, now, budget=budget or BUDGET_SECONDS, payload=payload)
    if gear is None:
        try:
            gear = json.loads((Path(public_dir) / "gear.json").read_text(encoding="utf-8")).get("items") or {}
        except (OSError, ValueError):
            gear = {}
    body = build(archive_dir, payload, gear, now)
    body["read_this_run"] = read
    print(f"Cases, dismantles, crafts and battle loot read: {read}", flush=True)
    Path(public_dir).mkdir(parents=True, exist_ok=True)
    (Path(public_dir) / "cases.json").write_text(json.dumps(body, separators=(",", ":")), encoding="utf-8")
    (Path(public_dir) / "log_gaps.json").write_text(json.dumps(log_gaps(state, now), separators=(",", ":")), encoding="utf-8")
    return 2


GAP_DAYS = 31


def log_gaps(state, now):
    """The stretches of the game's logs a run could not read back to the last one (see collect),
    from the last GAP_DAYS, small enough for any page: the Stash uses it to say when a Deep
    search is worth running. Each gap is [stream, newest read before it, oldest read after it]."""
    first = (now - timedelta(days=GAP_DAYS)).isoformat()
    gaps = [g for g in state.get("gaps", []) if len(g) >= 3 and g[2] and g[2] >= first]
    return {"generated_at": now.isoformat(), "since": state.get("since"), "checked_at": state.get("checked_at"),
            "columns": ["stream", "from", "to"], "gaps": gaps}
