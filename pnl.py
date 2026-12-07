"""Profit over the last 24 hours and 7 days, for every player and every country's treasury, for
the suite's top bar. Small on purpose: a page reads one row, not a month of fills.

  players   - id: [trading 24h, trading 7d, crafting 24h, crafting 7d, held 24h, held 7d, held pieces 24h, 7d]
  countries - id: [treasury trading 24h, treasury trading 7d]

Trading is realised profit, as on the trader tables: a sale in the window matched to that
account's earlier buys of the good (up to 30 days back), oldest first. Players count their own
trades; a treasury counts the trades labelled for it (labels began on 30 Nov). Crafting goes
by craft time, as on the crafter table: the tier 4+ pieces crafted in the window that have sold
(or been dismantled), against what they cost to make. Held: what the ones still held are worth
today over their cost, apart from it.
Writes public/pnl.json.
"""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import traders


def _sum(sales, now):
    """{account: [24h, 7d]} from [(account, unix time, profit)]."""
    day, week, out = (now - timedelta(hours=24)).timestamp(), (now - timedelta(days=7)).timestamp(), {}
    for acct, t, gain in sales:
        if t < week:
            continue
        r = out.setdefault(acct, [0.0, 0.0])
        r[1] += gain
        if t >= day:
            r[0] += gain
    return out


def build(now, trade_sales, treasury_sales, craft_hours, craft_held=None):
    """trade_sales / treasury_sales: [(id, unix time, profit)]; craft_hours: {id: {'YYYY-MM-DDTHH': profit}} by
    craft hour; craft_held: {id: [24h, 7d, pieces 24h, pieces 7d]}."""
    day_key = (now - timedelta(hours=24)).strftime("%Y-%m-%dT%H")
    week_key = (now - timedelta(days=7)).strftime("%Y-%m-%dT%H")
    players = {pid: [r[0], r[1], 0.0, 0.0, 0.0, 0.0, 0, 0] for pid, r in _sum(trade_sales, now).items()}
    for pid, h in (craft_held or {}).items():
        r = players.setdefault(pid, [0.0] * 6 + [0, 0])
        for i, v in enumerate(h[:4]):
            r[4 + i] += v
    for pid, hours in (craft_hours or {}).items():
        r = players.setdefault(pid, [0.0] * 6 + [0, 0])
        for h, v in hours.items():
            if h >= week_key:
                r[3] += v
                if h > day_key:     # the hour 24h ago is mostly outside the last 24 hours
                    r[2] += v
    countries = {acct[2:]: r for acct, r in _sum(treasury_sales, now).items() if acct.startswith("c:")}
    return {"generated_at": now.isoformat(),
            "columns": {"players": ["trading_24h", "trading_7d", "crafting_24h", "crafting_7d", "held_24h", "held_7d", "held_pieces_24h", "held_pieces_7d"],
                        "countries": ["treasury_24h", "treasury_7d"]},
            "players": {pid: [round(v) for v in r] for pid, r in sorted(players.items()) if any(round(v) for v in r)},
            "countries": {cid: [round(v) for v in r] for cid, r in sorted(countries.items())}}


def write_pnl(public_dir, archive_dir, payload, now, trade_sales, craft_hours, craft_held=None):
    treasury = []
    traders.score(traders.load_fills(archive_dir, payload, now, treasury=True), sales=treasury)
    Path(public_dir).mkdir(parents=True, exist_ok=True)
    (Path(public_dir) / "pnl.json").write_text(json.dumps(build(now, trade_sales, treasury, craft_hours, craft_held), separators=(",", ":")),
                                               encoding="utf-8")
    return 1
