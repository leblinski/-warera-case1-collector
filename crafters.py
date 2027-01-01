"""What each player's steel and scrap returned: crafting over the last 7 and 30 days, per player.

The recipe is the Calculator's: a tier-t craft uses 6*3^(t-1) scrap and 2^(t-1) steel for a
random piece of that tier (30% weapon, 14% each armour slot); aiming at one slot costs the
same scrap and twice the steel. The log does not say which crafts were aimed, so it is told
from how each player's crafts of a tier fall across the slots (aim_shares): a slot is aimed at
when random crafting would give that many of it less than 1% of the time, and only its surplus
over what random crafting explains is costed at twice the steel. A crafter who aims at helmets
for 40 of 100 crafts and crafts the other 60 at random pays 1.89x steel per helmet, not 2x.
'Own scrap' marks a crafter who bought less than half the scrap their gear needed.

Countries cannot craft: steel or scrap bought for a country (labelled since 30 Nov 2026) is
not material. Before the label, such buys cannot be told from a minister's own, which can only
inflate their steel unused and blend into their average price - it cannot make gear sales.

Steel and scrap bought over 30 days come from the archive: each finished day is boiled down
once to per-player totals (data/archive/crafting/<day>.json.gz, ~175 kB), and a run sums the
last 30 of those plus today.

The 7-day table and the top bar's crafting figures go by craft time, from the game's own craft
log (cases.py reads it: who crafted which piece, with which rolls, at what hour). Tier 4+ gear
only: lower tiers cost more to make than they sell for and are crafted for other reasons.
  - Each piece is costed when it is crafted: its steel and scrap by the recipe (its aimed share
    from that player's last 30 days of crafts), taken from what they had bought, oldest first,
    at what they paid; what they had not bought at the market price then (the last known one).
  - A sale of that player's gear is matched to a piece they crafted with the same code and
    rolls, oldest first: sold for, against what it cost. A dismantle the same way, against the
    scrap it gave at the market price. Gear they did not craft (bought, from cases) is not
    crafting and matches nothing.
  - Pieces they still hold are valued at today's price for their rolls (gear.json), separately
    ("held"), never in the result.
  - A window (24 h, 7 days) holds the pieces crafted in it: what those sold or dismantled for,
    and what is left of them held. A piece crafted before the window counts nowhere, held or
    sold later. So a day's result grows as its pieces sell, and moves with nothing else.
The ledger (data/crafting_ledger.json) is handed from run to run in the Actions cache like the
rolling cache: it changes every run, and a file like that committed every 15 minutes bloats the
repository. An hour is final 2 hours after it ends; until then it is worked out afresh each run.
Crafts are logged by hour from 7 Dec 2026; those before it are taken at the start of their day.
Each player's crafts are logged from 2 Dec 2026 (CRAFT_LOG_FROM), with their rolls from 6 Dec:
a craft without rolls matches a sale or dismantle of that item whose rolls match nothing else.

The 30-day table (crafters30.json) and profit by day (daily.json) come from the same ledger,
which keeps pieces 31 days. Days in the window before CRAFT_LOG_FROM (until 1 Jan 2027) still
come from gear sold: each sale costed as crafted, from the steel and scrap that player had
bought, oldest first (score), and kept apart in each row's before_log.

"""
from __future__ import annotations

import gzip
import json
import math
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
RANDOM_P = {"weapon": 0.30, "helmet": 0.14, "chest": 0.14, "boots": 0.14, "gloves": 0.14, "pants": 0.14}
AIM_P = 0.01        # a slot is aimed at when random crafting would give that many of it less than 1% of the time
CRAFT_LOG_FROM = "2026-12-02"   # each player's crafts are in the game's log from this day; before it, from gear sold


def _tail(k, n, p):
    """P(X >= k) for X ~ Binomial(n, p)."""
    if k <= 0:
        return 1.0
    if k > n:
        return 0.0
    lp, lq = math.log(p), math.log1p(-p)
    terms = [math.lgamma(n + 1) - math.lgamma(i + 1) - math.lgamma(n - i + 1) + i * lp + (n - i) * lq for i in range(k, n + 1)]
    m = max(terms)
    return min(1.0, math.exp(m) * sum(math.exp(x - m) for x in terms))


def aim_shares(counts):
    """{slot: share of that slot's crafts that were aimed at it} from one player's crafts of one tier
    ({slot: n}). A slot is aimed at when random crafting would hardly ever give that many of it
    (AIM_P); the slots that pass nothing tell how much of the rest was random: if they came out
    at R times their random odds, R of all crafts were random and the aimed slots' surplus over
    R * odds was aimed. So a pure aimer is 100% aimed, and a player who aims at helmets
    a little on top of random crafting gets only that surplus."""
    counts = {s: n for s, n in counts.items() if s in RANDOM_P and n > 0}
    n = sum(counts.values())
    if not n:
        return {}
    aimed = {s for s, k in counts.items() if _tail(k, n, RANDOM_P[s]) < AIM_P}
    if not aimed:
        return {}
    rest_p = sum(p for s, p in RANDOM_P.items() if s not in aimed)
    rest_q = sum(k for s, k in counts.items() if s not in aimed) / n
    r = min(1.0, rest_q / rest_p) if rest_p else 0.0
    out = {}
    for s in aimed:
        q = counts[s] / n
        a = max(0.0, q - r * RANDOM_P[s])
        if a > 0:
            out[s] = a / q
    return out


def scrap_n(t):
    return 6 * 3 ** (t - 1)


def _worn_count(code, n, scraps):
    """How many of n pieces dismantled together were worn out in battle: the game dismantles those
    itself for a third of the scrap a player's own dismantle gives (2 x 3^(t-1) against 2 x 3^t, as
    fighting.py). 0 when the scrap fits no split."""
    t, _ = craft_piece(code)
    if not t or not n:
        return 0
    low, high = 2 * 3 ** (t - 1), scrap_n(t)
    w = (n * high - scraps) / (high - low)
    return int(round(w)) if abs(w - round(w)) < 1e-6 and 0 <= round(w) <= n else 0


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


def _top_aim(shares, counts):
    """[slot with the most aimed pieces, share of that slot's crafts aimed at it] or [None, 0]."""
    if not shares:
        return [None, 0]
    slot = max(shares, key=lambda s: shares[s] * counts.get(s, 0))
    return [slot, round(shares[slot], 2)]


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
    aimed_by = {}                                                 # per player: {tier: {slot: aimed share}}
    for pid, r in tot["players"].items():
        aimed_by[pid] = {int(tier): aim_shares({s: v[0] for s, v in slots.items()}) for tier, slots in r[6].items()}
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
                    need_steel += n * steel_n(t) * (1 + aimed_by.get(pid, {}).get(t, {}).get(slot, 0.0))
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
        tiers = [[int(t), sum(v[0] for v in slots.values())] + _top_aim(aimed_by[pid].get(int(t), {}), {s: v[0] for s, v in slots.items()})
                 for t, slots in sorted(r[6].items(), key=lambda kv: int(kv[0]))]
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
            "rules": {"aim_p": AIM_P, "min_tier": MIN_TIER, "costing": "oldest purchases first, day by day"},
            "columns": ["id", "steel_bought", "steel_price", "scrap_bought", "scrap_price", "own_scrap", "pieces", "tiers",
                        "revenue", "materials", "result", "steel_left"],
            "crafters": rows}


def from_payload(payload, since, hourly=False, sales=False):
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
                if sales:                       # each sale with its rolls, for the ledger
                    _gear_sale(days[key(ts)], t, code)
                else:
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


def _rows(led, first, day1, tot, gear, now_hk, hours=None, held=None):
    """One table row per player with tier 4+ crafts since hour `first` (see build's columns)."""
    rows = []
    for pid in sorted(set(led.made) | set(led.held)):
        s7 = led.summary(pid, first, gear)
        if not s7["crafted"]:
            continue
        if hours is not None:
            hours[pid] = {h: v[2] - v[3] + v[5] - v[6] for h, v in led.made.get(pid, {}).items() if h >= first}
        if held is not None:
            s1 = led.summary(pid, day1, gear)
            held[pid] = [s1["held_gain"], s7["held_gain"], s1["held"], s7["held"]]
        r = tot["players"].get(pid) or [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, {}]
        tiers, need_scrap = [], 0
        for tier, slots in sorted(led.gear.get(pid, {}).items(), key=lambda kv: int(kv[0])):
            n = sum(k for rows_ in slots.values() for h, k in rows_ if h >= first)
            if n:
                tiers.append([int(tier), n] + led._aimed(pid, int(tier), now_hk))
                need_scrap += n * scrap_n(int(tier))
        rev, mat = s7["revenue"] + s7["dis_value"], s7["cost"] + s7["dis_cost"]
        rows.append([pid, round(r[0]), round(r[1] / r[0], 4) if r[0] else None, round(r[2]), round(r[3] / r[2], 4) if r[2] else None,
                     1 if need_scrap and r[2] < need_scrap * 0.5 else 0, s7["sold"], tiers, round(rev), round(mat), round(rev - mat),
                     round(sum(q for q, _, _ in led.lots.get(pid, {}).get("steel", []))),
                     s7["crafted"], s7["dis"], s7["held"], round(s7["held_gain"]), s7["unvalued"], round(s7["held_cost"])])
    return rows


def build(payload, now, archive_dir=None, hours=None, ledger_file=None, gear=None, held=None, keep=None):
    """Last 7 days, by craft time: each crafter's tier 4+ pieces crafted in the window, what the
    ones they sold or dismantled returned against what they cost to make, and what the ones they
    still hold are worth today (see the top). `hours`, when given, collects each crafter's result
    by craft hour, and `held`, [24h, 7d] gain on what they still hold and [24h, 7d] pieces, for the top bar."""
    since = now - WINDOW
    first, day1 = _hk(since), _hk(now - timedelta(hours=24))
    led = ledger(archive_dir, payload, now, ledger_file)
    if keep is not None:
        keep["ledger"] = led
    tot = _new()
    for _, agg in from_payload(payload, since, hourly=True):
        merge(tot, agg)
    mk = _day_market(tot)
    rows = _rows(led, first, day1, tot, gear, _hk(now), hours, held)
    rows.sort(key=lambda row: row[8], reverse=True)
    return {"generated_at": now.isoformat(), "from": since.isoformat(), "window_days": 7,
            "market": {"steel": mk["steel"] and round(mk["steel"], 5), "scraps": mk["scraps"] and round(mk["scraps"], 5)},
            "rules": {"aim_p": AIM_P, "min_tier": MIN_TIER,
                      "costing": "by craft time: each piece costed when crafted (own purchases oldest first, else market), "
                                 "sales matched to it by item and rolls; unsold valued at today's price for its rolls"},
            "columns": ["id", "steel_bought", "steel_price", "scrap_bought", "scrap_price", "own_scrap", "pieces", "tiers",
                        "revenue", "materials", "result", "steel_left", "crafted", "dismantled", "held", "held_gain", "held_unvalued",
                        "held_cost"],
            "crafters": rows}


# ---- The ledger ----------------------------------------------------------------------------
LEDGER_V = 7                         # worn-out crafted pieces (worn) are kept from Jan 2027 on without a new version: a rebuild outruns the job; 3: by craft time, from the game's craft log; 4: pieces from cases and bought too; 5: newest first; 6: unrolled dismantles newest first too; 7: aimed share, 30 days, crafts before rolls were logged
LEDGER_LAG = timedelta(hours=2)      # an hour is final this long after it ends
PIECE_DAYS = 8                       # pieces held this long show on the Stash
KEEP_DAYS = LONG_DAYS + 1            # pieces and their results kept this long, for the 30-day table
NO_ROLL = "?"                        # a craft logged without its rolls (2-5 Dec 2026)
AIM_DAYS = 30
MAX_LOTS = 60                        # per player and good; the two oldest merge beyond it
IDLE_DAYS = 45                       # a player whose newest lot is this old is dropped
GEAR_SLOTS = {"weapon", "helmet", "chest", "boots", "gloves", "pants"}


def craft_piece(code):
    """(tier, slot) for gear whose crafting is counted (tier 4+), else (None, None)."""
    t, slot = tier_slot(code or "")
    return (t, slot) if t and t >= MIN_TIER and slot in GEAR_SLOTS else (None, None)


def _hk(ts):
    return ts.strftime("%Y-%m-%dT%H")


def _floor_hour(ts):
    return ts.replace(minute=0, second=0, microsecond=0)


def _value(gear, code, roll):
    """Today's price for a piece with these rolls (as cases.gear_value)."""
    g = (gear or {}).get(code) or {}
    r = (g.get("rolls") or {}).get(roll) or {}
    v = r.get("price") if r.get("price") is not None else g.get("level")
    return float(v) if v is not None else None


class Ledger:
    """Each player's steel and scrap in stock ([qty, price, hour], oldest first), the last market
    prices, their recent crafts by tier and slot (the aim rule), crafts and dismantles read from
    the game's log but not yet costed (pending, by hour), the tier 4+ pieces they still hold
    ({"code|rolls": [[hour got, cost], ...]} for ones they crafted, [hour, cost, "k"] for ones a case
    gave them, costed at the case's price then, and [hour, paid, "b"] for ones they bought) and, by
    craft hour, what came of the crafted ones (made: [crafted, sold, sold for, their cost,
    dismantled, scrap value, their cost]). A sale or dismantle takes the oldest piece with that
    code and those rolls, whatever its source; only crafted ones count toward crafting profit."""

    def __init__(self, state=None):
        st = state or {}
        self.watermark = st.get("watermark")
        self.price = st.get("price", {"steel": None, "scraps": None})
        self.lots = st.get("lots", {})
        self.gear = st.get("gear", {})
        self.pending = st.get("pending", {})
        self.held = st.get("held", {})
        self.made = st.get("made", {})
        self.seen = st.get("seen", {})
        self.orphan = st.get("orphan", {})   # {pid: {"code|rolls": [hour, ...]}}: sold or dismantled, held by nothing
        self.worn = st.get("worn", {})       # {pid: {craft hour: [["code|rolls", scrap value], ...]}}: crafted, worn out in battle

    def state(self):
        return {"v": LEDGER_V, "watermark": self.watermark, "price": self.price, "lots": self.lots, "gear": self.gear,
                "pending": self.pending, "held": self.held, "made": self.made, "seen": self.seen, "orphan": self.orphan,
                "worn": self.worn}

    def _take(self, pid, good, qty, fallback):
        spent, q = 0.0, qty
        stock = self.lots.get(pid, {}).get(good, [])
        while q > 1e-9 and stock:
            k = min(q, stock[0][0]); spent += k * stock[0][1]; stock[0][0] -= k; q -= k
            if stock[0][0] <= 1e-9:
                stock.pop(0)
        return spent + q * (fallback or 0.0), q

    def _counts(self, pid, tier, hk):
        """Their crafts of this tier by slot in the AIM_DAYS up to hk."""
        start = _hk(datetime.fromisoformat(hk + ":00:00+00:00") - timedelta(days=AIM_DAYS))
        counts = Counter()
        for slot, rows in self.gear.get(pid, {}).get(str(tier), {}).items():
            counts[slot] = sum(n for h, n in rows if start < h <= hk)
        return counts

    def _aimed(self, pid, tier, hk):
        """[slot they aim at most, share of its crafts aimed] or [None, 0] (for the tables)."""
        counts = self._counts(pid, tier, hk)
        return _top_aim(aim_shares(counts), counts)

    def _out(self, pid, code, roll, hk):
        """The newest piece they hold with this code and these rolls, by hk: (hour, cost, source).
        Newest, because a piece that leaves without a trace (worn out, given away, dismantled
        before rolls were logged) is an old one: matching sales oldest first would let its ghost
        take every later sale of the same rolls and keep the real piece "held" instead."""
        rows = self.held.get(pid, {}).get(f"{code}|{roll}")
        i = len(rows or ())
        while i and rows[i - 1][0] > hk:
            i -= 1
        if not i:
            return None
        row = rows.pop(i - 1)
        if not rows:
            del self.held[pid][f"{code}|{roll}"]
        return row[0], row[1], (row[2] if len(row) > 2 else "c")

    def _out_code(self, pid, code, hk):
        """A dismantle logged without its rolls (before 6 Dec 2026): the newest bought, case or loot
        piece of that item held then, whatever its rolls, as a sale would take. Gear used up in
        battle is dismantled by the game for the least scrap its rarity gives, so most of these
        are pieces worn out; from 6 Dec they come with their rolls and take the very piece."""
        best, since = None, _hk(datetime.fromisoformat(hk + ":00:00+00:00") - timedelta(days=PIECE_DAYS))
        for key, rows in self.held.get(pid, {}).items():
            if key.split("|", 1)[0] != code:
                continue
            for i, row in enumerate(rows):
                if len(row) > 2 and row[2] != "c" and since <= row[0] <= hk and (best is None or row[0] > best[2]):
                    best = (key, i, row[0])
        if best:
            rows = self.held[pid][best[0]]
            rows.pop(best[1])
            if not rows:
                del self.held[pid][best[0]]

    def _orphan(self, pid, code, roll, hk):
        """A sale or dismantle that took no piece: one the collector never saw them get (from a stretch
        of the game's log it could not read, or older than it keeps). The Stash cancels against
        these the pieces it fills in from the player's own log."""
        if roll != NO_ROLL:
            self.orphan.setdefault(pid, {}).setdefault(f"{code}|{roll}", []).append(hk)

    def _in(self, pid, code, roll, hk, cost, src):
        rows = self.held.setdefault(pid, {}).setdefault(f"{code}|{roll}", [])
        row = [hk, round(cost, 4), src]
        i = len(rows)
        while i and rows[i - 1][0] > hk:                         # oldest first
            i -= 1
        rows.insert(i, row)

    def _made(self, pid, h):
        return self.made.setdefault(pid, {}).setdefault(h, [0, 0, 0.0, 0.0, 0, 0.0, 0.0])

    def step(self, hk, agg):
        """One hour: buying, then the hour's crafts (all of them first, so the aim rule sees the
        batch), then gear sold, then gear dismantled."""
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
        todo = self.pending.pop(hk, {})
        for pid, ev in todo.items():
            crafts = [e for e in ev if e[0] == "c"]
            hist = self.gear.setdefault(pid, {}) if crafts else None
            for _, code, roll, n in crafts:
                t, slot = craft_piece(code)
                hist.setdefault(str(t), {}).setdefault(slot, []).append([hk, n])
            shares = {}
            for _, code, roll, n in crafts:
                t, slot = craft_piece(code)
                if t not in shares:
                    shares[t] = aim_shares(self._counts(pid, t, hk))
                steel = steel_n(t) * (1 + shares[t].get(slot, 0.0))
                rows = self.held.setdefault(pid, {}).setdefault(f"{code}|{roll}", [])
                for _ in range(n):
                    c1, _ = self._take(pid, "steel", steel, self.price["steel"])
                    c2, _ = self._take(pid, "scraps", scrap_n(t), self.price["scraps"])
                    rows.append([hk, round(c1 + c2, 4)])
                self._made(pid, hk)[0] += n
            for e in ev:
                if e[0] in ("k", "l"):                            # from a case, at the case's price;
                    _, code, roll, n, gold = e                    # battle loot, at nothing
                    for _ in range(n):
                        self._in(pid, code, roll, hk, gold / n, e[0])
        for sale in agg.get("sales", []):
            seller, code, roll, price = sale[:4]
            buyer = sale[4] if len(sale) > 4 else None
            got = self._out(seller, code, roll, hk) or self._out(seller, code, NO_ROLL, hk)
            if not got:
                self._orphan(seller, code, roll, hk)
            if got and got[2] == "c":
                m = self._made(seller, got[0]); m[1] += 1; m[2] += price; m[3] += got[1]
            if buyer and buyer != seller:
                self._in(buyer, code, roll, hk, price, "b")
        for pid, ev in todo.items():
            for e in ev:
                if e[0] == "x":
                    for _ in range(e[2]):
                        self._out_code(pid, e[1], hk)
                if e[0] != "d":
                    continue
                _, code, roll, n, scraps = e
                worn = _worn_count(code, n, scraps)
                for i in range(n):
                    got = self._out(pid, code, roll, hk) or self._out(pid, code, NO_ROLL, hk)
                    if not got:
                        self._orphan(pid, code, roll, hk)
                    if got and got[2] == "c":
                        sv = scraps / n * (self.price["scraps"] or 0.0)
                        m = self._made(pid, got[0]); m[4] += 1; m[5] += sv; m[6] += got[1]
                        if i < worn and roll != NO_ROLL:
                            self.worn.setdefault(pid, {}).setdefault(got[0], []).append([f"{code}|{roll}", round(sv, 4)])

    def kept_by_day(self, pid, start, gear):
        """What the crafted pieces that were kept, not sold, add by craft day at today's price for
        their rolls: the ones still held (value against cost) and the ones worn out in battle (value
        in place of the scrap the game gave back, which made counts as a dismantle). Unpriced: nothing."""
        out = {}
        for h, rows in self.worn.get(pid, {}).items():
            if h >= start:
                for key, sv in rows:
                    val = _value(gear, *key.split("|", 1))
                    if val is not None:
                        out[h[:10]] = out.get(h[:10], 0.0) + val - sv
        for key, rows in self.held.get(pid, {}).items():
            val = _value(gear, *key.split("|", 1))
            if val is None:
                continue
            for row in rows:
                if row[0] >= start and (len(row) < 3 or row[2] == "c"):
                    out[row[0][:10]] = out.get(row[0][:10], 0.0) + val - row[1]
        return out

    def summary(self, pid, start, gear):
        s = {"crafted": 0, "sold": 0, "revenue": 0.0, "cost": 0.0, "dis": 0, "dis_value": 0.0, "dis_cost": 0.0,
             "held": 0, "held_gain": 0.0, "held_cost": 0.0, "unvalued": 0}
        for h, v in self.made.get(pid, {}).items():
            if h >= start:
                for k, i in (("crafted", 0), ("sold", 1), ("revenue", 2), ("cost", 3), ("dis", 4), ("dis_value", 5), ("dis_cost", 6)):
                    s[k] += v[i]
        for key, rows in self.held.get(pid, {}).items():
            code, roll = key.split("|", 1)
            val = _value(gear, code, roll)
            for row in rows:
                h, cost = row[0], row[1]
                if h >= start and (len(row) < 3 or row[2] == "c"):
                    s["held"] += 1
                    if val is None:
                        s["unvalued"] += 1
                    else:
                        s["held_gain"] += val - cost; s["held_cost"] += cost
        return s

    def prune(self, now):
        keep, aim, idle = _hk(now - timedelta(days=KEEP_DAYS)), _hk(now - timedelta(days=AIM_DAYS + 1)), _hk(now - timedelta(days=IDLE_DAYS))
        for pid in list(self.made):
            self.made[pid] = {h: [round(x, 4) for x in v] for h, v in self.made[pid].items() if h >= keep}
            if not self.made[pid]:
                del self.made[pid]
        for pid in list(self.worn):
            self.worn[pid] = {h: v for h, v in self.worn[pid].items() if h >= keep}
            if not self.worn[pid]:
                del self.worn[pid]
        for pid in list(self.held):
            for key in list(self.held[pid]):
                rows = [x for x in self.held[pid][key] if x[0] >= keep]
                if rows:
                    self.held[pid][key] = rows
                else:
                    del self.held[pid][key]
            if not self.held[pid]:
                del self.held[pid]
        gone = _hk(now - timedelta(days=PIECE_DAYS + 1))
        for pid in list(self.orphan):
            for key in list(self.orphan[pid]):
                rows = [h for h in self.orphan[pid][key] if h >= gone]
                if rows:
                    self.orphan[pid][key] = rows
                else:
                    del self.orphan[pid][key]
            if not self.orphan[pid]:
                del self.orphan[pid]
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
        for hk in [h for h in self.pending if h < keep]:
            del self.pending[hk]
        old = (now - timedelta(days=3)).date().isoformat()
        for day in [d for d in self.seen if d < old]:
            del self.seen[day]

    def read_crafts(self, archive_dir, days, drop_before=None, clamp=None, kinds=("c", "d", "k", "l", "x")):
        """New tier 4+ crafts, dismantles and case drops from the cases day files (data/archive/cases), each
        counted once (seen), into pending at the hour they happened: by hour where the file has
        it (from 7 Dec 2026), else at the start of the day. Before drop_before: left out (older
        than the window); before clamp (an hour already final): at clamp. Dismantles logged
        without their rolls (the per-player counts before 6 Dec 2026) come as ["x", code, n]."""
        store = Path(archive_dir) / "cases" if archive_dir else None
        for day in days:
            path = store / f"{day}.json.gz" if store else None
            if not path or not path.exists():
                continue
            with gzip.open(path, "rt", encoding="utf-8") as f:
                body = json.load(f)
            seen = self.seen.setdefault(day, {})
            for pid, p in body.get("players", {}).items():
                if "x" in kinds:
                    for code, n in (p.get("d") or {}).items():
                        if not craft_piece(code)[0]:
                            continue
                        n -= sum(v[0] for v in ((p.get("dr") or {}).get(code) or {}).values())
                        key = f"x|{pid}|{code}"
                        new = n - seen.get(key, 0)
                        if new <= 0:
                            continue
                        seen[key] = n
                        hk = f"{day}T00"
                        if drop_before and hk < drop_before:
                            continue
                        if clamp and hk < clamp:
                            hk = clamp
                        self.pending.setdefault(hk, {}).setdefault(pid, []).append(["x", code, new])
                for kind, total, hourly in (("c", p.get("cr") or {}, p.get("ch") or {}), ("d", p.get("dr") or {}, p.get("dh") or {}),
                                            ("k", {}, p.get("kh") or {}), ("l", {}, p.get("lh") or {})):
                    if kind not in kinds:
                        continue
                    want = {}
                    for hh, codes in hourly.items():
                        for code, rolls in codes.items():
                            for roll, v in rolls.items():
                                want[(hh, code, roll)] = v
                    if kind == "c" and day < CRAFT_LOG_FROM:
                        continue                                  # before it, crafting comes from gear sold
                    if kind == "c":                               # crafts logged without their rolls (2-5 Dec)
                        for code, n in (p.get("c") or {}).items():
                            n -= sum((total.get(code) or {}).values())
                            if n > 0 and craft_piece(code)[0]:
                                want[("r", code, NO_ROLL)] = n
                    for code, rolls in total.items():
                        if not craft_piece(code)[0]:
                            continue
                        for roll, v in rolls.items():
                            n, sc = (v, 0.0) if kind == "c" else (v[0], v[1])
                            for (hh, c2, r2), w in want.items():
                                if c2 == code and r2 == roll:
                                    n -= w if kind == "c" else w[0]
                                    sc -= 0.0 if kind == "c" else w[1]
                            if n > 0:
                                want[("r", code, roll)] = n if kind == "c" else [n, sc]
                    for (hh, code, roll), v in want.items():
                        key = f"{kind}|{pid}|{hh}|{code}|{roll}"
                        had = seen.get(key, 0 if kind == "c" else [0, 0.0])
                        n = (v - had) if kind == "c" else (v[0] - had[0])
                        if n <= 0:
                            continue
                        seen[key] = v
                        hk = f"{day}T{'00' if hh == 'r' else hh}"
                        if drop_before and hk < drop_before:
                            continue
                        if clamp and hk < clamp:
                            hk = clamp
                        ev = ["c", code, roll, n] if kind == "c" else [kind, code, roll, n, round(v[1] - had[1], 4)]
                        self.pending.setdefault(hk, {}).setdefault(pid, []).append(ev)


def archive_hours(archive_dir, day):
    """One archived day as hourly totals {'YYYY-MM-DDTHH': totals}, like day_totals, with each
    gear sale (seller, code, rolls, price) in "sales"."""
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
            _gear_sale(hours[_hk(_ts(sale["sold_at"]))], sale)
    return hours


def _gear_sale(agg, t, code=None):
    code = code or t.get("item_code", "")
    tier, slot = tier_slot(code)
    price = float(t["money"]) / float(t["quantity"])
    add_gear(agg, t.get("seller_id"), tier, slot, price)
    if craft_piece(code)[0] and t.get("seller_id"):
        for _ in range(int(t["quantity"])):
            agg.setdefault("sales", []).append([t["seller_id"], code, roll_key(t.get("skills")), price, t.get("buyer_id")])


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
    for hk, agg in from_payload(payload, max(since, after), hourly=True, sales=True):
        if hk not in out:
            out[hk] = agg
    lo, hi = _hk(since), _hk(until)
    return {hk: agg for hk, agg in out.items() if lo <= hk < hi}


def _run(led, archive_dir, payload, since, until):
    aggs, h = hours_between(archive_dir, payload, since, until), since
    while h < until:
        led.step(_hk(h), aggs.get(_hk(h)) or _new())
        h += timedelta(hours=1)


def _days(a, b):
    out, d = [], a.date()
    while d <= b.date():
        out.append(d.isoformat()); d += timedelta(days=1)
    return out


def ledger(archive_dir, payload, now, path=None):
    """The ledger as of now: final hours from the saved ledger (brought up to date and saved), the
    last two hours worked out on top of it and not saved. Without a saved ledger (the first run,
    a new LEDGER_V, or a lost cache), the last 30 days (from CRAFT_LOG_FROM) are rebuilt from the
    archive, the 15 days before them as starting stock. Without `path` nothing is kept."""
    path = Path(path) if path else None
    cutoff = _floor_hour(now) - LEDGER_LAG
    led = None
    if path and path.exists():
        try:
            st = json.loads(path.read_text(encoding="utf-8"))
            if st.get("v") == LEDGER_V and st.get("watermark") and (st.get("lots") or st.get("held") or st.get("made")):
                led = Ledger(st)
        except (OSError, ValueError):
            led = None
    if led is None:
        start = max(_floor_hour(now) - timedelta(days=LONG_DAYS), datetime.fromisoformat(CRAFT_LOG_FROM + "T00:00:00+00:00"))
        led = Ledger()
        seed = start - timedelta(days=SEED_DAYS)              # dismantles too, so pieces bought then
        led.read_crafts(archive_dir, _days(seed, start), drop_before=_hk(seed), kinds=("d", "x"))   # and gone go
        _run(led, archive_dir, payload, seed, start)
        led.watermark = start.isoformat()
        led.read_crafts(archive_dir, _days(start, now), drop_before=_hk(start))
    else:
        mark = datetime.fromisoformat(led.watermark)
        led.read_crafts(archive_dir, _days(mark - timedelta(days=1), now), clamp=_hk(mark))
    mark = datetime.fromisoformat(led.watermark)
    if mark < cutoff:
        _run(led, archive_dir, payload, mark, cutoff)
        led.watermark = cutoff.isoformat()
    led.prune(now)
    if path:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(led.state(), separators=(",", ":"), sort_keys=True), encoding="utf-8")
        tmp.replace(path)
    live = Ledger(json.loads(json.dumps(led.state())))
    _run(live, archive_dir, payload, datetime.fromisoformat(led.watermark), _floor_hour(now) + timedelta(hours=1))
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


def build_long(archive_dir, payload, now, led=None, gear=None, days=LONG_DAYS, daily=None):
    """The last `days` days (today and the `days` whole days before it). From CRAFT_LOG_FROM by craft
    time, from the ledger, as the 7-day table; the days before it (until they leave the window)
    still from gear sold (score), in each row's "before_log" [revenue, materials, result, pieces]
    and added into its totals. `daily`, when given, gets each crafter's result by day: by craft
    day from the log, by day sold before it. Unlike the table, it also counts the crafted pieces kept:
    still held, or worn out in battle, at today's price for their rolls (Ledger.kept_by_day), so
    gear crafted to fight in shows what it was worth, not only the bad rolls dismantled."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    since = midnight - timedelta(days=days)
    window = _archived(archive_dir, since.date().isoformat(), midnight.date().isoformat())
    last = window[-1][0] if window else None
    after = datetime.fromisoformat(last + "T00:00:00+00:00") + timedelta(days=1) if last else since
    window += [d for d in from_payload(payload, after) if d[0] > (last or "")]
    tot = _new()
    for _, agg in window:
        merge(tot, agg)
    mk = _day_market(tot)
    first = max(_hk(since), CRAFT_LOG_FROM + "T00")
    rows = _rows(led, first, first, tot, gear, _hk(now)) if led else []
    early_daily, early = {}, {}
    pre = [d for d in window if d[0] < CRAFT_LOG_FROM]
    if pre:
        seed = _archived(archive_dir, (since - timedelta(days=SEED_DAYS)).date().isoformat(), since.date().isoformat())
        old = score(pre, now, since, len(pre), seed, early_daily)
        c = {k: i for i, k in enumerate(old["columns"])}
        early = {r[0]: r for r in old["crafters"]}
    by = {r[0]: r for r in rows}
    for pid, e in early.items():
        row = by.get(pid)
        if row is None:
            r = tot["players"].get(pid) or [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, {}]
            row = [pid, round(r[0]), round(r[1] / r[0], 4) if r[0] else None, round(r[2]), round(r[3] / r[2], 4) if r[2] else None,
                   e[c["own_scrap"]], 0, [], 0, 0, 0, round(sum(q for q, _, _ in led.lots.get(pid, {}).get("steel", []))) if led else e[c["steel_left"]],
                   0, 0, 0, 0, 0, 0]
            by[pid] = row; rows.append(row)
        rev, mat, res, n = e[c["revenue"]], e[c["materials"]], e[c["result"]], e[c["pieces"]]
        row[6] += n; row[8] += rev; row[9] += mat; row[10] += res
        if not row[7]:
            row[7] = e[c["tiers"]]
        row.append([rev, mat, res, n])
    for row in rows:
        if len(row) < 19:
            row.append(None)
    rows.sort(key=lambda row: row[8], reverse=True)
    if daily is not None:
        for row in rows:
            pid, per = row[0], {}
            for h, v in (led.made.get(pid, {}) if led else {}).items():
                if h >= first:
                    per[h[:10]] = per.get(h[:10], 0.0) + v[2] - v[3] + v[5] - v[6]
            for d, v in (led.kept_by_day(pid, first, gear) if led else {}).items():
                per[d] = per.get(d, 0.0) + v
            for d, v in early_daily.get(pid, {}).items():
                per[d] = per.get(d, 0.0) + v
            daily[pid] = per
    return {"generated_at": now.isoformat(), "from": since.isoformat(), "window_days": days, "craft_log_from": CRAFT_LOG_FROM,
            "market": {"steel": mk["steel"] and round(mk["steel"], 5), "scraps": mk["scraps"] and round(mk["scraps"], 5)},
            "rules": {"aim_p": AIM_P, "min_tier": MIN_TIER,
                      "costing": "from craft_log_from by craft time, as crafters.json; the days before it from gear sold "
                                 "(each sale costed as crafted, oldest purchases first), in before_log"},
            "columns": ["id", "steel_bought", "steel_price", "scrap_bought", "scrap_price", "own_scrap", "pieces", "tiers",
                        "revenue", "materials", "result", "steel_left", "crafted", "dismantled", "held", "held_gain", "held_unvalued",
                        "held_cost", "before_log"],
            "crafters": rows}


# ---- Still held: each player's tier 4+ pieces, for the suite's "Still yours" ------------------
HELD_SHARDS = [f"{i:02x}" for i in range(256)]   # by the player id's last two characters (its first ones are a timestamp)
SELL_MIN = 3                         # sales of one roll before its own time to sell is used, else the item's


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    return None if not n else (xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2)


def sell_times(payload, now, days=7):
    """{code: {roll: seconds, "": seconds}}: how long tier 4+ pieces took to sell (listed to sold),
    median over the collector's last `days` of sales, by item and rolls and for the item overall."""
    since, out = now - timedelta(days=days), {}
    for code, cat in (payload or {}).get("categories", {}).items():
        if not craft_piece(code)[0]:
            continue
        by = defaultdict(list)
        for t in cat.get("transactions") or []:
            secs = t.get("time_to_sell_seconds")
            if secs is None and t.get("offer_created_at") and t.get("sold_at"):
                secs = (_ts(t["sold_at"]) - _ts(t["offer_created_at"])).total_seconds()
            if secs is None or secs < 0 or not t.get("sold_at") or _ts(t["sold_at"]) < since:
                continue
            by[roll_key(t.get("skills"))].append(secs); by[""].append(secs)
        if by:
            out[code] = {k: round(_median(v)) for k, v in by.items() if k == "" or len(v) >= SELL_MIN}
    return out


def holdings(led, gear, sells, now):
    """The held pieces as {shard: {"players": {pid: rows}, "px": {"code|rolls": [price, by level, sells in]}}},
    a row being [code, rolls, source (c crafted, k case, b bought, l battle loot), pieces, oldest hour, newest hour,
    cost of them all, [[hour, cost] of each piece, oldest first]] (each, so a page can leave out pieces its
    player marked gone and still show newer ones). Price: the gear valuation's for those rolls, else the item's level (by level 1);
    sells in: seconds, the rolls' own median or the item's, null if unknown. And "orphans": {pid: {"code|rolls":
    [hour, ...]}}, their sales and dismantles in those days that took no piece they were seen to get."""
    out = {c: {"players": {}, "px": {}} for c in HELD_SHARDS}
    keep = _hk(now - timedelta(days=PIECE_DAYS))
    for pid, keys in led.held.items():
        shard = out.get(pid[-2:].lower())
        if shard is None:
            continue
        rows = []
        for key, pieces in keys.items():
            code, roll = key.split("|", 1)
            if roll == NO_ROLL:
                continue                                          # rolls unknown: not on the Stash
            by = {}
            for row in pieces:
                if row[0] < keep:
                    continue
                src = row[2] if len(row) > 2 else "c"
                a = by.setdefault(src, [row[0], row[0], 0, 0.0, []])
                a[0] = min(a[0], row[0]); a[1] = max(a[1], row[0]); a[2] += 1; a[3] += row[1]
                a[4].append([row[0], round(row[1], 2)])
            for src, (first, last, n, cost, each) in sorted(by.items()):
                rows.append([code, roll, src, n, first, last, round(cost, 2), sorted(each)])
            if by and key not in shard["px"]:
                g = (gear or {}).get(code) or {}
                # the valuation keys rolls "a=1;b=2", this ledger "a=1,b=2": a two-stat piece
                # never matched and every one of them fell back to the item's level
                r = (g.get("rolls") or {}).get(";".join(sorted(p for p in roll.replace(";", ",").split(",") if p))) or {}
                price, level = (r.get("price"), 0) if r.get("price") is not None else (g.get("level"), 1)
                st = (sells or {}).get(code) or {}
                secs = st.get(roll, st.get(""))
                shard["px"][key] = [round(float(price), 4) if price is not None else None, level, secs]
        if rows:
            rows.sort(key=lambda x: (x[0], x[1], x[2]))
            shard["players"][pid] = rows
    for pid, keys in led.orphan.items():
        shard = out.get(pid[-2:].lower())
        if shard is None:
            continue
        got = {k: sorted(h for h in hs if h >= keep) for k, hs in keys.items()}
        got = {k: v for k, v in got.items() if v}
        if got:
            shard.setdefault("orphans", {})[pid] = got
    return out


def write_held(public_dir, led, gear, payload, now):
    """public/held/<last two characters of the player id>.json, every shard every run (an empty one
    clears what was there)."""
    folder = Path(public_dir) / "held"
    folder.mkdir(parents=True, exist_ok=True)
    shards = holdings(led, gear, sell_times(payload, now), now)
    for c, body in shards.items():
        body = {"generated_at": now.isoformat(), "days": PIECE_DAYS,
                "columns": ["code", "rolls", "source", "pieces", "first_hour", "last_hour", "cost", "each"],
                "px_columns": ["price", "by_level", "sells_in_seconds"], **body}
        tmp = folder / f"{c}.json.tmp"
        tmp.write_text(json.dumps(body, separators=(",", ":")), encoding="utf-8")
        tmp.replace(folder / f"{c}.json")
    return len(shards)


def write_crafters(public_dir, payload, now, archive_dir=None, daily=None, hours=None, ledger_file=None, gear=None, held=None):
    Path(public_dir).mkdir(parents=True, exist_ok=True)
    keep = {}
    (Path(public_dir) / "crafters.json").write_text(json.dumps(build(payload, now, archive_dir, hours, ledger_file, gear, held, keep),
                                                               separators=(",", ":")), encoding="utf-8")
    files = 1 + write_held(public_dir, keep["ledger"], gear, payload, now)
    if archive_dir is None:
        return files
    write_crafting_days(archive_dir, now)
    (Path(public_dir) / "crafters30.json").write_text(json.dumps(build_long(archive_dir, payload, now, keep["ledger"], gear, daily=daily),
                                                                 separators=(",", ":")), encoding="utf-8")
    return files + 1
