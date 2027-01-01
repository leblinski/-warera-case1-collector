"""Profit day by day, summed by country: trading (realised, by the day of the sale) and crafting
(each piece by the day it was crafted, as the crafting table, plus the pieces kept - still held or
worn out in battle - at today's price for their rolls; before 2 Dec 2026, gear sold that
day against what its steel and scrap cost), over the last 30 days.

Per country rather than per player so the file stays small; a page sums countries into
alliances. Players count for the country they are in now. Writes public/daily.json.
"""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

DAYS = 30


def build(payload, now, trade_daily, craft_daily, days=DAYS):
    users = payload.get("users") or {}
    first = (now - timedelta(days=days - 1)).date()
    names = [(first + timedelta(days=i)).isoformat() for i in range(days)]
    at = {d: i for i, d in enumerate(names)}
    out = {}
    for col, src in ((0, trade_daily), (1, craft_daily)):
        for pid, per_day in (src or {}).items():
            cid = (users.get(pid) or {}).get("country") or "none"
            for day, v in per_day.items():
                i = at.get(day)
                if i is None:
                    continue
                row = out.setdefault(cid, [[0.0, 0.0, 0, 0] for _ in names])[i]
                row[col] += v
                row[2 + col] += 1
    return {"generated_at": now.isoformat(), "days": names,
            "columns": ["trading_profit", "crafting_profit", "traders_selling", "crafters_selling"],
            "countries": {cid: [[round(r[0]), round(r[1]), r[2], r[3]] for r in rows] for cid, rows in sorted(out.items())}}


def write_daily(public_dir, payload, now, trade_daily, craft_daily):
    Path(public_dir).mkdir(parents=True, exist_ok=True)
    (Path(public_dir) / "daily.json").write_text(json.dumps(build(payload, now, trade_daily, craft_daily), separators=(",", ":")),
                                                 encoding="utf-8")
    return 1
