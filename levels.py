"""Each equipment piece's price level over the last few hours, for pricing a craft on them.

A single roll is far too thin to price on three hours of sales - most rolls of a mythic piece
do not trade in a day. A piece's level is not: every sale of the piece says how far the market
sits from that roll's usual price, whichever roll it was. So the craft page keeps each roll's
price relative to the others (the 24-48 hour pricing it already uses) and moves the whole piece
to where its recent sales put it.

The level is the median, over the piece's sales in the window, of the sale price over the price
the page would have used for that exact roll - against both of the page's pricings, because a
ratio is only meaningful against the price it is applied to:

  auto - the roll's own collected median (24 hours, 48 where thin), as summary.json carries it
  best - the per-roll price in gear.json, falling back to auto where the fit has none, as the
         page does

The same sales the pricing counts are counted here (eligible, and not off a stale listing).
A sale of a roll with no price says nothing about the level and is left out; n is the number
that did count. Writes public/levels.json:

  {"windows": [1, 3, 6], "items": {code: {"3": {"auto": [level, n], "best": [level, n]}, ...}}}

A window with no priced sale is absent. The page decides how many sales it takes to trust one.
"""
from __future__ import annotations

import json
import statistics
from datetime import timedelta
from pathlib import Path

WINDOWS = (1, 3, 6)


def _median_stat(row):
    """The roll's selected median, as the page's auto pricing reads it."""
    if not isinstance(row, dict):
        return None
    for name in ("selected", "fallback_48h"):
        stat = row.get(name)
        if isinstance(stat, dict) and stat.get("median"):
            return float(stat["median"])
    return None


def build_levels(payload, now, gear, unpack, stale, parse_time, roll_key):
    """{code: {window: {"auto": [level, n], "best": [level, n]}}} from the retained sales.

    unpack, stale, parse_time and roll_key are the collector's own, passed in so this module
    reads the stored rows exactly as the pricing does and cannot drift from it.
    """
    longest = now - timedelta(hours=max(WINDOWS))
    items = {}
    for code, category in payload.get("categories", {}).items():
        rolls = category.get("rolls") or {}
        fitted = ((gear or {}).get(code) or {}).get("rolls") or {}
        ratios = {w: {"auto": [], "best": []} for w in WINDOWS}
        for stored in category.get("transactions", []):
            tx = unpack(stored, code)
            if not tx.get("eligible_for_comps") or not tx.get("roll_key") or stale(tx):
                continue
            try:
                sold = parse_time(tx["sold_at"])
            except Exception:
                continue
            if not longest < sold <= now:
                continue
            price = tx.get("unit_price")
            if not price or price <= 0:
                continue
            auto = _median_stat(rolls.get(tx["roll_key"]))
            skills = (json.loads(tx["roll_key"]) or {}).get("skills") or {}
            fit = fitted.get(roll_key(skills)) if skills else None
            best = float(fit["price"]) if isinstance(fit, dict) and fit.get("price") else auto
            for w in WINDOWS:
                if sold > now - timedelta(hours=w):
                    if auto:
                        ratios[w]["auto"].append(price / auto)
                    if best:
                        ratios[w]["best"].append(price / best)
        out = {}
        for w in WINDOWS:
            cell = {basis: [round(statistics.median(vals), 4), len(vals)]
                    for basis, vals in ratios[w].items() if vals}
            if cell:
                out[str(w)] = cell
        if out:
            items[code] = out
    return items


def write_levels(public_dir, payload, now, gear, unpack, stale, parse_time, roll_key):
    items = build_levels(payload, now, gear, unpack, stale, parse_time, roll_key)
    record = {"generated_at": payload["generated_at"], "windows": list(WINDOWS),
              "note": "Per piece, the median of recent sale price over the price used for that "
                      "roll: auto against the roll's collected median, best against gear.json "
                      "(auto where the fit has none). [level, sales counted].",
              "items": items}
    path = Path(public_dir) / "levels.json"
    path.write_text(json.dumps(record, separators=(",", ":")), encoding="utf-8")
    return 1
