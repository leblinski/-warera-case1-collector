"""Fighting, by country: battle loot and gear worn out in battle, day by day.

Battle gear (the five armour slots and the six weapons) worn out in a fight is dismantled by the
game itself, for a third of the scraps the same piece gives when a player dismantles it by hand:
2 x 3^(tier - 1) against 2 x 3^tier. So in the cases day files (data/archive/cases, where
players[id].dr holds {code: {rolls: [pieces, scraps]}}, kept from 6 Dec 2026) a piece of battle
gear that gave exactly that third was worn out; anything else is a player's own dismantle and is
left out here. Tools (pickaxes, flasks and the like) are not battle gear.

A worn-out piece is valued at today's price for its rolls (gear.json, as cases.json values a
dismantle), and its scraps at today's scrap price. Loot is logged per player without rolls, so an
item is valued at the average of what that item dropped with that day, at today's prices; a good
(no rolls) at its market price. Both are today's prices, so days compare by quantity, not by what
the market did.

Players count for the country they are in now (users.json). Those not named yet are summed under
"none"; unnamed() lists the busiest of them, so the name lookups can reach them in later runs.

Purple, yellow and red gear (tiers 4, 5 and 6, armour and weapons alike) is what war builds fight
in; casual players wear tiers 1 to 3. So top_wearers counts the players who wore out a piece of
tier 4 or above that day, a day-by-day count of active war builds, and t4/t5/t6_net is the gold
those tiers cost after the scraps the game gives back.

tiers sums every player's day, game-wide, by the highest armour tier (1 to 6) they wore out that day:
how many such player-days, the battle gear they wore out (pieces and value) and their loot (items
and value). Players who wore out no armour are left out of it. It shows what loot comes back on
cheap gear against dear gear. Totals only, no players.

The days run from START, or from DAYS ago once that is later.

public/fighting.json, rewritten every run:
  {"generated_at", "days": [day, ...], "columns": COLUMNS,
   "countries": {country_id or "none": [[...COLUMNS], ...one row per day]},
   "tier_columns": TIER_COLUMNS, "tiers": [[[...TIER_COLUMNS] for tiers 1 to 6], ...one per day]}
Nothing here can fail a run.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

from cases import _load_day, gear_value, tier_of

DAYS = 30
START = date(2026, 12, 13)
TOP = 4   # purple and above
ARMOUR = ("helmet", "chest", "pants", "boots", "gloves")
WEAPONS = ("knife", "gun", "rifle", "sniper", "tank", "jet")
COLUMNS = ["looters", "loot_items", "loot_value", "wearers", "worn_items", "worn_value", "worn_scrap_value",
           "top_wearers", "t4_net", "t5_net", "t6_net"]
TIER_COLUMNS = ["players", "worn_items", "worn_value", "loot_items", "loot_value"]
UNNAMED_DAYS = 2
UNNAMED_LIMIT = 500


def battle_gear(code):
    if code in WEAPONS:
        return True
    m = re.match(r"^([a-z]+)\d$", code or "")
    return bool(m) and m.group(1) in ARMOUR


def worn_out(code, pieces, scraps):
    """Whether these pieces gave the third of the scraps the game pays for gear worn out in battle."""
    t = tier_of(code)
    return bool(pieces) and bool(t) and battle_gear(code) and abs(scraps / pieces - 2 * 3 ** (t - 1)) < 1e-6


def _loot_prices(day, com, gear):
    """What one of each item dropped that day is worth at today's prices."""
    out = {}
    for code, rolls in (day.get("loot") or {}).items():
        p = (com.get(code) or {}).get("price")
        if p is not None and "" in rolls:
            out[code] = float(p)
            continue
        vs = [(gear_value(gear, code, roll), n) for roll, n in rolls.items()]
        n = sum(m for v, m in vs if v is not None)
        out[code] = sum(v * m for v, m in vs if v is not None) / n if n else None
    return out


def player_day(p, loot_price, gear, scrap_price, cache):
    """loot_items, loot_value, worn_items, worn_value, worn_scrap_value, {tier: net gold} for
    tiers 4 to 6, and the highest armour tier worn out (0 for none), for one player's day."""
    lc = p.get("lc") or {}
    ln = sum(lc.values())
    lv = sum(n * (loot_price.get(code) or 0.0) for code, n in lc.items())
    wn, wv, ws, top, arm = 0, 0.0, 0.0, {}, 0
    for code, rolls in (p.get("dr") or {}).items():
        t = tier_of(code) or 0
        for roll, (n, sc) in rolls.items():
            if not worn_out(code, n, sc):
                continue
            k = (code, roll)
            if k not in cache:
                cache[k] = gear_value(gear, code, roll)
            wn += n
            wv += n * (cache[k] or 0.0)
            if code[:-1] in ARMOUR and t > arm:
                arm = t
            ws += sc * scrap_price
            if t >= TOP:
                top[t] = top.get(t, 0.0) + n * (cache[k] or 0.0) - sc * scrap_price
    return ln, lv, wn, wv, ws, top, arm


def build(archive_dir, payload, gear, now, days=DAYS):
    users = payload.get("users") or {}
    com = payload.get("commodities") or {}
    scrap = float((com.get("scraps") or {}).get("price") or 0.0)
    store = Path(archive_dir) / "cases"
    last = now.date()
    first = max(START, last - timedelta(days=days - 1))
    names = [(first + timedelta(days=i)).isoformat() for i in range((last - first).days + 1)]
    out, cache = {}, {}
    tiers = [[[0, 0, 0.0, 0, 0.0] for _ in range(6)] for _ in names]
    for i, day in enumerate(names):
        if not (store / f"{day}.json.gz").exists():
            continue
        d = _load_day(store, day)
        price = _loot_prices(d, com, gear)
        for pid, p in (d.get("players") or {}).items():
            if not p.get("lc") and not p.get("dr"):
                continue
            ln, lv, wn, wv, ws, top, arm = player_day(p, price, gear, scrap, cache)
            if not ln and not wn:
                continue
            if 1 <= arm <= 6:
                tr = tiers[i][arm - 1]
                tr[0] += 1; tr[1] += wn; tr[2] += wv; tr[3] += ln; tr[4] += lv
            cid = (users.get(pid) or {}).get("country") or "none"
            row = out.setdefault(cid, [[0, 0, 0.0, 0, 0, 0.0, 0.0, 0, 0.0, 0.0, 0.0] for _ in names])[i]
            if ln:
                row[0] += 1; row[1] += ln; row[2] += lv
            if wn:
                row[3] += 1; row[4] += wn; row[5] += wv; row[6] += ws
            if top:
                row[7] += 1
                for t, v in top.items():
                    row[4 + t] += v
    return {"generated_at": now.isoformat(), "days": names, "columns": COLUMNS,
            "countries": {cid: [[r[0], r[1], round(r[2], 2), r[3], r[4], round(r[5], 2), round(r[6], 2),
                                 r[7], round(r[8], 2), round(r[9], 2), round(r[10], 2)] for r in rows]
                          for cid, rows in sorted(out.items())},
            "tier_columns": TIER_COLUMNS,
            "tiers": [[[r[0], r[1], round(r[2], 2), r[3], round(r[4], 2)] for r in day] for day in tiers]}


def unnamed(archive_dir, users, now, days=UNNAMED_DAYS, limit=UNNAMED_LIMIT):
    """Fighters seen in the last few days (loot or worn-out gear) with no country yet, busiest first."""
    store = Path(archive_dir) / "cases"
    busy = defaultdict(int)
    for k in range(days):
        day = (now - timedelta(days=k)).date().isoformat()
        if not (store / f"{day}.json.gz").exists():
            continue
        for pid, p in (_load_day(store, day).get("players") or {}).items():
            if (users.get(pid) or {}).get("country"):
                continue
            n = sum((p.get("lc") or {}).values())
            n += sum(m for code, rolls in (p.get("dr") or {}).items() for m, sc in rolls.values() if worn_out(code, m, sc))
            if n:
                busy[pid] += n
    return [pid for pid, _ in sorted(busy.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]]


def write_fighting(public_dir, archive_dir, payload, now, gear=None):
    if gear is None:
        try:
            gear = json.loads((Path(public_dir) / "gear.json").read_text(encoding="utf-8")).get("items") or {}
        except (OSError, ValueError):
            gear = {}
    Path(public_dir).mkdir(parents=True, exist_ok=True)
    (Path(public_dir) / "fighting.json").write_text(json.dumps(build(archive_dir, payload, gear, now), separators=(",", ":")),
                                                    encoding="utf-8")
    return 1
