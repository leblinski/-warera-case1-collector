"""What each player's steel and scrap returned: crafting over the last 7 and 30 days, per player.

The recipe is the Calculator's: a tier-t craft uses 6*3^(t-1) scrap and 2^(t-1) steel for a
random piece of that tier (30% weapon, 14% each armour slot); aiming at one slot costs the
same scrap and twice the steel. A player who bought steel and kept it, and sold gear, is
counted as a crafter. Each piece they sold is costed as crafted: a tier where one slot is
most of their sales (60%+, from 20 pieces) as aimed at it, otherwise as random. Each sale uses
up the steel and scrap they had bought, oldest first, at what they paid; what they had not
bought - older stock, own production, scrap from worn gear - is valued at that day's market
price. 'Own scrap' marks a crafter who bought less than half the scrap their gear needed.

Countries cannot craft: steel or scrap bought for a country (labelled since 30 Nov 2026) is
not material. Before the label, such buys cannot be told from a minister's own, which can only
inflate their steel unused and blend into their average price - it cannot make gear sales.

7 days comes from the collector's own caches. 30 days comes from the archive: each finished day
is boiled down once to per-player totals (data/archive/crafting/<day>.json.gz, ~175 kB), and a
run sums the last 30 of those plus today.

The 7-day table and the top bar's crafting figures come from a ledger kept between runs
(data/crafting_ledger.json, handed from run to run in the Actions cache like the rolling cache:
it changes every run, and a file like that committed every 15 minutes bloats the repository): each finished hour is costed once, with each player's
purchases carried forward oldest first, and never recalculated, so a figure only moves when
that player sells gear (or buys material). An hour is final 2 hours after it ends (trades can
reach the collector a little late); until then it is worked out afresh each run. Material a
player had not bought is valued at the market price of the hour it sold in, or the last known
price when that hour had no trades. Whether they aimed at a slot is decided at each sale, from
their last 30 days of sales up to and including that hour. Before the ledger (until 7 Dec 2026)
every run re-costed the whole week from a window whose start slid by the hour, and its result
wobbled from run to run.

What it cannot see: gear they crafted and still hold or have listed, and gear they bought or
won in cases rather than crafted. The first shows as steel not yet in sold gear; the second
makes their result look worse than it was.
"""
from __future__ import annotations

import gzip
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

WINDOW = timedelta(days=7)
LONG_DAYS = 30
REBUILD_DAYS = 9   # the trade archive still rewrites its last days
SEED_DAYS = 15    # days before a window whose purchases are its starting stock
# Crafting tiers 1-3 costs a third to a half more than the piece sells for (measured over 83
# days), so nobody crafts them: that gear comes from cases. Only tier 4 and up counts as crafted.
MIN_TIER = 4
AIM_SHARE, AIM_MIN = 0.6, 20


def scrap_n(t):
    return 6 * 3 ** (t - 1)


def steel_n(t):
    return 2 ** (t - 1)


def _personal(tag):
    return tag is None or tag == "?"


def _ts(v):
    return datetime.fromisoformat(v.replace("Z", "+00:00"))


WEAPON = {"knife": 1, "gun": 2, "rifle": 3, "sniper": 4, "tank": 5, "jet": 6}


def tier_slot(code):
    if code in WEAPON:
        return WEAPON[code], "weapon"
    m = re.match(r"^([a-z]+)(\d)$", code)
    return (int(m.group(2)), m.group(1)) if m else (None, None)


def _new():
    return {"market": {"steel": [0.0, 0.0], "scraps": [0.0, 0.0]}, "players": {}}


def _player(agg, pid):
    return agg["players"].setdefault(pid, [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, {}])   # steel q,g  scrap q,g  steel sold  scrap sold  gear


def add_trade(agg, good, q, p, buyer, seller, buyer_for="?", seller_for="?"):
    mk = agg["market"][good]; mk[0] += q; mk[1] += q * p
    o = 0 if good == "steel" else 2
    if buyer and buyer != seller and _personal(buyer_for):
        r = _player(agg, buyer); r[o] += q; r[o + 1] += q * p
    if seller and buyer != seller and _personal(seller_for):
        _player(agg, seller)[4 + o // 2] += q


def add_gear(agg, seller, tier, slot, price):
    if not seller or not tier or tier < MIN_TIER:
        return
    g = _player(agg, seller)[6].setdefault(str(tier), {}).setdefault(slot, [0, 0.0])
    g[0] += 1; g[1] += price


def roll_key(skills):
    """A piece's rolls as one key, as cases.py writes them."""
    return ",".join(f"{k}={skills[k]}" for k in sorted(skills or {}))


def add_gear_buy(agg, buyer, code, skills, price):
    """A piece of gear bought on the market, by item code (any tier) and rolls: what it cost, should
    they dismantle that same piece later."""
    if not buyer or not tier_slot(code)[0]:
        return
    g = agg.setdefault("gb", {}).setdefault(buyer, {}).setdefault(code, {}).setdefault(roll_key(skills), [0, 0.0])
    g[0] += 1; g[1] += price


def gear_bought(archive_dir, payload, first, now):
    """{player: {code: {rolls: [pieces, gold]}}}: gear bought from the day `first` (YYYY-MM-DD) to now. Finished
    days from the boiled-down archive (data/archive/crafting), the rest from the collector's caches."""
    out, last = {}, None

    def add(pid, code, roll, n, g):
        a = out.setdefault(pid, {}).setdefault(code, {}).setdefault(roll, [0, 0.0]); a[0] += n; a[1] += g
    for day, d in _archived(archive_dir, first, now.date().isoformat()):
        if "gb" not in d:          # boiled before gear buys were kept: the caches cover it if they can
            continue
        last = day
        for pid, codes in d["gb"].items():
            for code, rolls in codes.items():
                for roll, (n, g) in rolls.items():
                    add(pid, code, roll, n, g)
    since = datetime.fromisoformat((last or first) + "T00:00:00+00:00") + (timedelta(days=1) if last else timedelta(0))
    for code, cat in (payload or {}).get("categories", {}).items():
        if not tier_slot(code)[0]:
            continue
        for t in cat.get("transactions") or []:
            if t.get("buyer_id") and t.get("quantity") and _ts(t["sold_at"]) >= since:
                add(t["buyer_id"], code, roll_key(t.get("skills")), 1, float(t["money"]) / float(t["quantity"]))
    return out


def merge(into, other):
    for good in ("steel", "scraps"):
        for i in (0, 1):
            into["market"][good][i] += other["market"][good][i]
    for pid, r in other["players"].items():
        t = _player(into, pid)
        for i in range(6):
            t[i] += r[i]
        for tier, slots in r[6].items():
            for slot, (n, rev) in slots.items():
                g = t[6].setdefault(tier, {}).setdefault(slot, [0, 0.0]); g[0] += n; g[1] += rev


def _day_market(agg):
    return {g: (v[1] / v[0] if v[0] else None) for g, v in agg["market"].items()}


def score(days, now, since, n_days, seed=(), daily=None):
    """Each crafter's result, day by day: every gear sale uses up the steel and scrap that player
    had already bought, oldest first, at what they paid; what they had not bought (older stock,
    their own production, scrap from worn gear) is valued at that day's market price. `seed`
    days run first, only to build up the stock bought before the window. Within a day, buying
    is taken to come before crafting."""
    seed = list(seed); days = list(days)
    # the window's totals, to know who crafted and which slots they aimed at
    tot = _new()
    for _, agg in days:
        merge(tot, agg)
    aimed_by = {}
    for pid, r in tot["players"].items():
        aimed = {}
        for tier, slots in r[6].items():
            n = sum(v[0] for v in slots.values())
            slot, k = max(((s, v[0]) for s, v in slots.items()), key=lambda x: x[1])
            if n >= AIM_MIN and k / n >= AIM_SHARE:
                aimed[int(tier)] = slot
        aimed_by[pid] = aimed
    crafters = {pid for pid, r in tot["players"].items() if r[6]}
    lots = defaultdict(lambda: {"steel": [], "scraps": []})       # per player: [[qty, price], ...] oldest first
    by_day = defaultdict(dict)                                    # per player: {day: gear sold - its materials}
    cost = defaultdict(float); bought_short = defaultdict(lambda: [0.0, 0.0]); used_steel = defaultdict(float)

    def take(pid, good, qty, fallback):
        """Use up `qty` from the player's own stock, oldest first; the rest at the day's market price."""
        spent, q = 0.0, qty
        stock = lots[pid][good]
        while q > 1e-9 and stock:
            k = min(q, stock[0][0]); spent += k * stock[0][1]; stock[0][0] -= k; q -= k
            if stock[0][0] <= 1e-9:
                stock.pop(0)
        return spent + q * (fallback or 0.0), q

    for in_window, (day, agg) in [(False, d) for d in seed] + [(True, d) for d in days]:
        mkt = _day_market(agg)
        for pid, r in agg["players"].items():
            if pid not in crafters:
                continue
            if r[0]:
                lots[pid]["steel"].append([r[0], r[1] / r[0]])
            if r[2]:
                lots[pid]["scraps"].append([r[2], r[3] / r[2]])
            if r[4]:
                take(pid, "steel", r[4], None)                    # steel they resold is not material
            if r[5]:
                take(pid, "scraps", r[5], None)
            need_steel = need_scrap = 0.0
            for tier, slots in r[6].items():
                t = int(tier)
                for slot, (n, _) in slots.items():
                    need_steel += n * steel_n(t) * (2 if aimed_by.get(pid, {}).get(t) == slot else 1)
                    need_scrap += n * scrap_n(t)
            if not (need_steel or need_scrap):
                continue
            c_steel, short_steel = take(pid, "steel", need_steel, mkt["steel"])
            c_scrap, short_scrap = take(pid, "scraps", need_scrap, mkt["scraps"])
            if in_window:
                rev_day = sum(v[1] for slots in r[6].values() for v in slots.values())
                by_day[pid][day] = by_day[pid].get(day, 0.0) + rev_day - c_steel - c_scrap
                cost[pid] += c_steel + c_scrap
                used_steel[pid] += need_steel
                bought_short[pid][0] += need_scrap; bought_short[pid][1] += short_scrap

    rows = []
    for pid in crafters:
        r = tot["players"][pid]
        sq, sg, cq, cg, steel_sold = r[0], r[1], r[2], r[3], r[4]
        if sq - steel_sold < 1:
            continue                                              # crafters buy and keep steel
        pieces = sum(v[0] for slots in r[6].values() for v in slots.values())
        rev = sum(v[1] for slots in r[6].values() for v in slots.values())
        need, short = bought_short[pid]
        own_scrap = need > 0 and short > need * 0.5
        tiers = [[int(t), sum(v[0] for v in slots.values()), aimed_by[pid].get(int(t))] for t, slots in sorted(r[6].items(), key=lambda kv: int(kv[0]))]
        left = sum(q for q, _ in lots[pid]["steel"])
        rows.append([pid, round(sq), round(sg / sq, 4) if sq else None, round(cq), round(cg / cq, 4) if cq else None,
                     1 if own_scrap else 0, pieces, tiers, round(rev), round(cost[pid]), round(rev - cost[pid]), round(left)])
    rows.sort(key=lambda row: row[8], reverse=True)
    if daily is not None:
        for row in rows:
            daily[row[0]] = by_day.get(row[0], {})
    mk = _day_market(tot)
    return {"generated_at": now.isoformat(), "from": since.isoformat(), "window_days": n_days,
            "market": {"steel": mk["steel"] and round(mk["steel"], 5), "scraps": mk["scraps"] and round(mk["scraps"], 5)},
            "rules": {"aim_share": AIM_SHARE, "aim_min": AIM_MIN, "min_tier": MIN_TIER, "costing": "oldest purchases first, day by day"},
            "columns": ["id", "steel_bought", "steel_price", "scrap_bought", "scrap_price", "own_scrap", "pieces", "tiers",
                        "revenue", "materials", "result", "steel_left"],
            "crafters": rows}


def from_payload(payload, since, hourly=False):
    """The collector's own caches since `since`, as day-by-day totals [(day, totals), ...], or
    hour by hour ('YYYY-MM-DDTHH') with hourly=True."""
    days = defaultdict(_new)
    key = (lambda ts: ts.strftime("%Y-%m-%dT%H")) if hourly else (lambda ts: ts.date().isoformat())
    for good in ("steel", "scraps"):
        for t in (payload.get("commodities", {}).get(good, {}).get("trades") or []):
            ts = _ts(t["sold_at"])
            if ts >= since:
                add_trade(days[key(ts)], good, float(t["quantity"]), float(t["unit_price"]), t.get("buyer_id"),
                          t.get("seller_id"), t.get("buyer_for", "?"), t.get("seller_for", "?"))
    for code, cat in payload.get("categories", {}).items():
        # Tier and slot from the item code (boots4, sniper): the game names its tiers
        # ('basic' ... 'mythic') rather than numbering them.
        tier, slot = tier_slot(code)
        if not tier:
            continue
        for t in cat.get("transactions") or []:
            ts = _ts(t["sold_at"])
            if t.get("quantity") and ts >= since:
                add_gear(days[key(ts)], t.get("seller_id"), tier, slot, float(t["money"]) / float(t["quantity"]))
    return sorted(days.items())


def _archived(archive_dir, first, before):
    out = []
    for path in sorted((Path(archive_dir) / "crafting").glob("*.json.gz")) if archive_dir else []:
        day = path.name[:10]
        if first <= day < before:
            with gzip.open(path, "rt", encoding="utf-8") as h:
                out.append((day, json.load(h)))
    return out


def build(payload, now, archive_dir=None, hours=None, ledger_file=None):
    """Last 7 days: who crafted, and what they bought and sold, from the caches; what their gear
    returned from the ledger (see the top). `hours`, when given, collects each crafter's result
    by hour, for the top bar."""
    since = now - WINDOW
    seed = _archived(archive_dir, (since - timedelta(days=SEED_DAYS)).date().isoformat(), since.date().isoformat())
    body = score(from_payload(payload, since, hourly=True), now, since, 7, seed)
    led = ledger(archive_dir, payload, now, ledger_file)
    first = _hk(since)
    c = {k: i for i, k in enumerate(body["columns"])}
    for row in body["crafters"]:
        pid = row[c["id"]]
        tot = [0.0, 0.0, 0.0, 0.0]
        for h, v in led.hours.get(pid, {}).items():
            if h >= first:
                tot = [a + b for a, b in zip(tot, v)]
        row[c["revenue"]], row[c["materials"]], row[c["result"]] = round(tot[0]), round(tot[1]), round(tot[0] - tot[1])
        row[c["own_scrap"]] = 1 if tot[2] > 0 and tot[3] > tot[2] * 0.5 else 0
        row[c["steel_left"]] = round(sum(q for q, _, _ in led.lots.get(pid, {}).get("steel", [])))
        if hours is not None:
            hours[pid] = {h: v[0] - v[1] for h, v in led.hours.get(pid, {}).items() if h >= first}
    body["crafters"].sort(key=lambda r: r[c["revenue"]], reverse=True)
    body["rules"]["costing"] = "ledger: each hour costed once, purchases oldest first"
    return body


# ---- The ledger ----------------------------------------------------------------------------
LEDGER_V = 2                         # 2: the first ledger was emptied by the test step
LEDGER_LAG = timedelta(hours=2)      # an hour is final this long after it ends
LEDGER_KEEP = timedelta(days=31)     # hourly results kept
AIM_DAYS = 30
MAX_LOTS = 60                        # per player and good; the two oldest merge beyond it
IDLE_DAYS = 45                       # a player whose newest lot is this old is dropped


def _hk(ts):
    return ts.strftime("%Y-%m-%dT%H")


def _floor_hour(ts):
    return ts.replace(minute=0, second=0, microsecond=0)


class Ledger:
    """Each player's steel and scrap still in stock ([qty, price, hour], oldest first), the last
    market prices, each crafter's recent gear sales (for the aim rule) and their results by hour:
    [revenue, materials, scrap needed, scrap not bought]."""

    def __init__(self, state=None):
        st = state or {}
        self.lots = st.get("lots", {})
        self.price = st.get("price", {"steel": None, "scraps": None})
        self.gear = st.get("gear", {})
        self.hours = st.get("hours", {})
        self.watermark = st.get("watermark")

    def state(self):
        return {"v": LEDGER_V, "watermark": self.watermark, "price": self.price, "lots": self.lots,
                "gear": self.gear, "hours": self.hours}

    def _take(self, pid, good, qty, fallback):
        spent, q = 0.0, qty
        stock = self.lots.get(pid, {}).get(good, [])
        while q > 1e-9 and stock:
            k = min(q, stock[0][0]); spent += k * stock[0][1]; stock[0][0] -= k; q -= k
            if stock[0][0] <= 1e-9:
                stock.pop(0)
        return spent + q * (fallback or 0.0), q

    def _aimed(self, pid, tier, hk):
        start = _hk(datetime.fromisoformat(hk + ":00:00+00:00") - timedelta(days=AIM_DAYS))
        counts = Counter()
        for slot, rows in self.gear.get(pid, {}).get(str(tier), {}).items():
            counts[slot] = sum(n for h, n in rows if h > start)
        n = sum(counts.values())
        if n < AIM_MIN:
            return None
        slot, k = counts.most_common(1)[0]
        return slot if k / n >= AIM_SHARE else None

    def step(self, hk, agg, record=True):
        """One hour: buying first, then the gear sold in it."""
        for g, p in _day_market(agg).items():
            if p:
                self.price[g] = p
        for pid, r in agg["players"].items():
            if r[0] or r[2]:
                lots = self.lots.setdefault(pid, {"steel": [], "scraps": []})
                for good, q, g in (("steel", r[0], r[1]), ("scraps", r[2], r[3])):
                    if q:
                        lots[good].append([q, g / q, hk])
                        while len(lots[good]) > MAX_LOTS:
                            (q1, p1, _), (q2, p2, h2) = lots[good][0], lots[good][1]
                            lots[good][0:2] = [[q1 + q2, (q1 * p1 + q2 * p2) / (q1 + q2), h2]]
            if r[4]:
                self._take(pid, "steel", r[4], None)              # steel they resold is not material
            if r[5]:
                self._take(pid, "scraps", r[5], None)
            if not r[6]:
                continue
            hist = self.gear.setdefault(pid, {})
            for tier, slots in r[6].items():
                for slot, (n, _) in slots.items():
                    hist.setdefault(str(tier), {}).setdefault(slot, []).append([hk, n])
            need_steel = need_scrap = rev = 0.0
            for tier, slots in r[6].items():
                t, aim = int(tier), self._aimed(pid, int(tier), hk)
                for slot, (n, money) in slots.items():
                    need_steel += n * steel_n(t) * (2 if aim == slot else 1)
                    need_scrap += n * scrap_n(t)
                    rev += money
            c_steel, _ = self._take(pid, "steel", need_steel, self.price["steel"])
            c_scrap, short = self._take(pid, "scraps", need_scrap, self.price["scraps"])
            if record:
                v = self.hours.setdefault(pid, {}).setdefault(hk, [0.0, 0.0, 0.0, 0.0])
                v[0] += rev; v[1] += c_steel + c_scrap; v[2] += need_scrap; v[3] += short

    def prune(self, now):
        keep, aim, idle = _hk(now - LEDGER_KEEP), _hk(now - timedelta(days=AIM_DAYS + 1)), _hk(now - timedelta(days=IDLE_DAYS))
        for pid in list(self.hours):
            self.hours[pid] = {h: [round(x, 4) for x in v] for h, v in self.hours[pid].items() if h >= keep}
            if not self.hours[pid]:
                del self.hours[pid]
        for pid in list(self.gear):
            for tier in list(self.gear[pid]):
                for slot in list(self.gear[pid][tier]):
                    rows = [x for x in self.gear[pid][tier][slot] if x[0] >= aim]
                    if rows:
                        self.gear[pid][tier][slot] = rows
                    else:
                        del self.gear[pid][tier][slot]
                if not self.gear[pid][tier]:
                    del self.gear[pid][tier]
            if not self.gear[pid]:
                del self.gear[pid]
        for pid in list(self.lots):
            lots = self.lots[pid]
            for good in lots:
                lots[good] = [[round(q, 4), round(p, 6), h] for q, p, h in lots[good] if q > 1e-6]
            newest = max([x[2] for good in lots for x in lots[good]] or [""])
            if newest < idle:
                del self.lots[pid]


def archive_hours(archive_dir, day):
    """One archived day as hourly totals {'YYYY-MM-DDTHH': totals}, like day_totals."""
    hours = defaultdict(_new)
    with gzip.open(Path(archive_dir) / "trades" / f"{day}.json.gz", "rt", encoding="utf-8") as h:
        rec = json.load(h)
    c = {k: i for i, k in enumerate(rec["columns"])}
    items, users = rec["items"], rec["users"]
    for r in rec["sales"]:
        good = items[r[c["item"]]] if 0 <= r[c["item"]] < len(items) else None
        if good not in ("steel", "scraps"):
            continue
        b = users[r[c["buyer"]]] if 0 <= r[c["buyer"]] < len(users) else None
        s = users[r[c["seller"]]] if 0 <= r[c["seller"]] < len(users) else None
        bf = r[c["buyer_for"]] if "buyer_for" in c and len(r) > c["buyer_for"] else "?"
        sf = r[c["seller_for"]] if "seller_for" in c and len(r) > c["seller_for"] else "?"
        add_trade(hours[f"{day}T{r[c['second_of_day']] // 3600:02d}"], good, float(r[c["quantity"]]), float(r[c["unit_price"]]), b, s, bf, sf)
    for sale in json.loads((Path(archive_dir) / f"{day}.json").read_text(encoding="utf-8")).get("sales", []):
        tier, slot = tier_slot(sale.get("item_code", ""))
        if tier and sale.get("quantity") and sale.get("sold_at"):
            add_gear(hours[_hk(_ts(sale["sold_at"]))], sale.get("seller_id"), tier, slot, float(sale["money"]) / float(sale["quantity"]))
    return hours


def hours_between(archive_dir, payload, since, until):
    """Hourly totals for since <= hour < until: archived days where the archive has them, the
    collector's caches after the last of them."""
    out, d, last = {}, since.date(), None
    while archive_dir and d < until.date() + timedelta(days=1):
        day = d.isoformat()
        if (Path(archive_dir) / "trades" / f"{day}.json.gz").exists() and (Path(archive_dir) / f"{day}.json").exists():
            out.update(archive_hours(archive_dir, day)); last = d
        d += timedelta(days=1)
    after = datetime.combine(last + timedelta(days=1), datetime.min.time(), since.tzinfo) if last else since
    for hk, agg in from_payload(payload, max(since, after), hourly=True):
        if hk not in out:
            out[hk] = agg
    lo, hi = _hk(since), _hk(until)
    return sorted((hk, agg) for hk, agg in out.items() if lo <= hk < hi)


def ledger(archive_dir, payload, now, path=None):
    """The ledger as of now: final hours from the saved ledger (brought up to date and saved), the
    last two hours worked out on top of it and not saved. Without a saved ledger (the first run,
    or a new LEDGER_V, or a lost cache), the last 7 days are rebuilt from the archive, the 15 days
    before them as starting stock. Without `path` nothing is kept."""
    path = Path(path) if path else None
    cutoff = _floor_hour(now) - LEDGER_LAG
    led = None
    if path and path.exists():
        try:
            st = json.loads(path.read_text(encoding="utf-8"))
            if st.get("v") == LEDGER_V and st.get("watermark") and (st.get("lots") or st.get("hours")):   # nothing at all: not a real one
                led = Ledger(st)
        except (OSError, ValueError):
            led = None
    if led is None:
        start = _floor_hour(now - WINDOW)
        led = Ledger()
        for hk, agg in hours_between(archive_dir, payload, start - timedelta(days=SEED_DAYS), start):
            led.step(hk, agg, record=False)
        led.watermark = start.isoformat()
    mark = datetime.fromisoformat(led.watermark)
    if mark < cutoff:
        for hk, agg in hours_between(archive_dir, payload, mark, cutoff):
            led.step(hk, agg)
        led.watermark = cutoff.isoformat()
        led.prune(now)
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(led.state(), separators=(",", ":"), sort_keys=True), encoding="utf-8")
            tmp.replace(path)
    # the provisional last hours, on a copy
    live = Ledger(json.loads(json.dumps(led.state())))
    for hk, agg in hours_between(archive_dir, payload, datetime.fromisoformat(led.watermark), _floor_hour(now) + timedelta(hours=1)):
        live.step(hk, agg)
    return live


def day_totals(archive_dir, day):
    """One finished day of the archive as per-player crafting totals."""
    agg = _new()
    with gzip.open(Path(archive_dir) / "trades" / f"{day}.json.gz", "rt", encoding="utf-8") as h:
        rec = json.load(h)
    c = {k: i for i, k in enumerate(rec["columns"])}
    items, users = rec["items"], rec["users"]
    for r in rec["sales"]:
        good = items[r[c["item"]]] if 0 <= r[c["item"]] < len(items) else None
        if good not in ("steel", "scraps"):
            continue
        b = users[r[c["buyer"]]] if 0 <= r[c["buyer"]] < len(users) else None
        s = users[r[c["seller"]]] if 0 <= r[c["seller"]] < len(users) else None
        bf = r[c["buyer_for"]] if "buyer_for" in c and len(r) > c["buyer_for"] else "?"
        sf = r[c["seller_for"]] if "seller_for" in c and len(r) > c["seller_for"] else "?"
        add_trade(agg, good, float(r[c["quantity"]]), float(r[c["unit_price"]]), b, s, bf, sf)
    for sale in json.loads((Path(archive_dir) / f"{day}.json").read_text(encoding="utf-8")).get("sales", []):
        tier, slot = tier_slot(sale.get("item_code", ""))
        if tier and sale.get("quantity"):
            add_gear(agg, sale.get("seller_id"), tier, slot, float(sale["money"]) / float(sale["quantity"]))
            add_gear_buy(agg, sale.get("buyer_id"), sale["item_code"], sale.get("skills"), float(sale["money"]) / float(sale["quantity"]))
    return agg


def write_crafting_days(archive_dir, now, keep=LONG_DAYS + 17):
    """Boil each finished archive day down once; the last few again, as the archive still fills them."""
    archive_dir = Path(archive_dir)
    out = archive_dir / "crafting"
    recent = (now.date() - timedelta(days=REBUILD_DAYS)).isoformat()
    first = (now.date() - timedelta(days=keep)).isoformat()
    written = 0
    for path in sorted((archive_dir / "trades").glob("*.json.gz")):
        day = path.name[:10]
        if day < first or day >= now.date().isoformat() or not (archive_dir / f"{day}.json").exists():
            continue
        target = out / f"{day}.json.gz"
        if target.exists() and day < recent:
            continue
        body = json.dumps(day_totals(archive_dir, day), separators=(",", ":"), sort_keys=True).encode("utf-8")
        if target.exists():
            with gzip.open(target, "rb") as h:
                if h.read() == body:
                    continue
        out.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".tmp")
        with gzip.open(tmp, "wb", compresslevel=9) as h:
            h.write(body)
        tmp.replace(target)
        written += 1
    return written


def build_long(archive_dir, payload, now, days=LONG_DAYS, daily=None):
    """The last `days` days: finished days from their archived totals, today from the caches,
    and SEED_DAYS before them as starting stock."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    since = midnight - timedelta(days=days)
    window = _archived(archive_dir, since.date().isoformat(), midnight.date().isoformat())
    last = window[-1][0] if window else None
    after = datetime.fromisoformat(last + "T00:00:00+00:00") + timedelta(days=1) if last else since
    window += [d for d in from_payload(payload, after) if d[0] > (last or "")]
    seed = _archived(archive_dir, (since - timedelta(days=SEED_DAYS)).date().isoformat(), since.date().isoformat())
    return score(window, now, since, days, seed, daily)


def write_crafters(public_dir, payload, now, archive_dir=None, daily=None, hours=None, ledger_file=None):
    Path(public_dir).mkdir(parents=True, exist_ok=True)
    (Path(public_dir) / "crafters.json").write_text(json.dumps(build(payload, now, archive_dir, hours, ledger_file), separators=(",", ":")), encoding="utf-8")
    if archive_dir is None:
        return 1
    write_crafting_days(archive_dir, now)
    (Path(public_dir) / "crafters30.json").write_text(json.dumps(build_long(archive_dir, payload, now, daily=daily), separators=(",", ":")), encoding="utf-8")
    return 2
