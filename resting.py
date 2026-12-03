"""Resting spots: how small orders left behind the best price have fared, by how thin the book was.

Backtest over the last 30 days of trades (the archive plus the cache) and book snapshots
(data/books): every 4 hours, for every good, an order of SIZE_H hours of the good's normal volume
(3 minutes of trading) 1, 2, 3, 5 and 8 price steps behind the best bid (buy) or ask (sell). Only
trades at or through its price count towards it, after the queue already waiting there. Then:
where the price was 6 and 24 hours after it was completely filled, in the order's favour.

Size matters: on 3 Dec 2026, an order 10x that size filled fully only after the price had fallen
through it, and was about level a day later instead of ~0.3% ahead. So results are for this size,
and the Market Floor suggests this size.

What decided the outcome was the size in front of it at better prices and the queue already at
its price, both in hours of the good's normal volume, so the result is a table over those two:
[cases, share filled within 24h, median hours to fill, average move 6h after, 24h after, median
hours to the first unit], pooled and per good. Per good and side, "zone" is the same over the cases
in the pooled good zone (filled 70%+, ahead a day later): some goods' own history shows no edge there.
Measured on 2 Dec 2026: thin and empty filled ~95% within ~10 minutes and the price was ~0.4%
better a day later; deep levels rarely filled and lost when they did.

Recomputed once a day, and again at the first run after the update watcher sees a new game
version (the history is then still mostly from before it, so the daily runs that follow matter
too). public/resting.json; the Market Floor's Resting spots tab reads it. Nothing here can
fail a run.
"""
from __future__ import annotations

import bisect
import json
import statistics as st
import time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

DAYS = 30
EVERY = 4 * 3600
STEPS = (1, 2, 3, 5, 8)
FRONT = (0.1, 0.5, 2)        # hours of volume in front: <0.1, 0.1-0.5, 0.5-2, >2
QUEUE = (0.05, 0.5)          # hours of volume already at the price: <0.05, 0.05-0.5, >0.5
SIZE_H = 0.05                # the order: 3 minutes of the good's normal volume
MIN_POOLED = 100
REFRESH = timedelta(hours=24)
BUDGET_SECONDS = 240


def _bucket(edges, v):
    return bisect.bisect_right(edges, v)


class Tape:
    """A good's trades, oldest first, with running sums for quick VWAP and volume over a span."""
    def __init__(self, rows):
        rows.sort()
        self.t = [r[0] for r in rows]; self.p = [r[1] for r in rows]; self.q = [r[2] for r in rows]
        self.cq = [0.0]; self.cg = [0.0]
        for p, q in zip(self.p, self.q):
            self.cq.append(self.cq[-1] + q); self.cg.append(self.cg[-1] + p * q)

    def span(self, t0, t1):
        return bisect.bisect_left(self.t, t0), bisect.bisect_left(self.t, t1)

    def volume(self, t0, t1):
        i, j = self.span(t0, t1); return self.cq[j] - self.cq[i]

    def vwap(self, t0, t1):
        i, j = self.span(t0, t1); q = self.cq[j] - self.cq[i]
        return (self.cg[j] - self.cg[i]) / q if q else None


def measure(tapes, snaps, deadline):
    cells = defaultdict(list)              # (good, side, front bucket, queue bucket) -> outcomes
    for g, S in snaps.items():
        tape = tapes.get(g)
        if not tape or not tape.t:
            continue
        last = -1e18
        for t, bids, asks in S:
            if time.monotonic() > deadline:
                return cells, False
            if t - last < EVERY or t < tape.t[0] + 86400 or t > tape.t[-1] - 86400:
                continue
            last = t
            prices = sorted({x[0] for x in bids} | {x[0] for x in asks})
            gaps = [round(b - a, 6) for a, b in zip(prices, prices[1:]) if b - a > 1e-9]
            hourly = tape.volume(t - 86400, t) / 24
            if not gaps or not hourly:
                continue
            tick = min(gaps)
            i, j = tape.span(t, t + 86400)
            for side, book in (("buy", bids), ("sell", asks)):
                best = book[0][0]
                levels = []
                for k in STEPS:
                    p = round(best - k * tick, 6) if side == "buy" else round(best + k * tick, 6)
                    if p <= 0 or abs(p - best) / best > 0.05:
                        continue
                    at = sum(q for x, q in book if abs(x - p) < 1e-9)
                    front = sum(q for x, q in book if (x > p + 1e-9 if side == "buy" else x < p - 1e-9))
                    levels.append([p, at + max(1.0, SIZE_H * hourly), front, at, 0.0, None, None])  # price, need, front, at, done, full fill, first unit
                for n in range(i, j):
                    px, q = tape.p[n], tape.q[n]
                    for lv in levels:
                        if lv[5] is None and (px <= lv[0] + 1e-9 if side == "buy" else px >= lv[0] - 1e-9):
                            lv[4] += q
                            if lv[6] is None and lv[4] > lv[3]:
                                lv[6] = tape.t[n]
                            if lv[4] >= lv[1]:
                                lv[5] = tape.t[n]
                for p, _, front, at, _, tf, t1 in levels:
                    out = [tf is not None, None, None, None, (t1 - t) / 3600 if t1 is not None else None]
                    if tf is not None:
                        out[1] = (tf - t) / 3600
                        for slot, h in ((2, 6), (3, 24)):
                            v = tape.vwap(tf + (h - 1) * 3600, tf + (h + 1) * 3600)
                            if v is not None:
                                out[slot] = (v - p) / p if side == "buy" else (p - v) / p
                    cells[(g, side, _bucket(FRONT, front / hourly), _bucket(QUEUE, at / hourly))].append(out)
    return cells, True


def build(archive_dir, books_dir, payload, now, budget=BUDGET_SECONDS):
    import reach
    import traders
    fills = traders.load_fills(archive_dir, payload, now, days=DAYS + 1)
    rows = defaultdict(list)
    for t, g, p, q, s, b in fills:
        rows[g].append((t, p, q))
    tapes = {g: Tape(r) for g, r in rows.items()}
    snaps = reach._load_books(books_dir, (now - timedelta(days=DAYS)).date().isoformat())
    snaps = {g: [(t, b, a) for t, b, a in S] for g, S in snaps.items() if g in tapes}
    cells, complete = measure(tapes, snaps, time.monotonic() + budget)
    pooled = defaultdict(list)
    for (g, side, fb, qb), outs in cells.items():
        pooled[(side, f"{fb}{qb}")] += outs
    table = {"buy": {}, "sell": {}}
    for (side, c), outs in pooled.items():
        table[side][c] = _summary(outs)
    zone = {k for k, v in pooled.items() if len(v) >= MIN_POOLED and table[k[0]][k[1]][1] >= 0.7 and (table[k[0]][k[1]][4] or 0) > 0}
    goods = defaultdict(lambda: {"buy": {"cells": {}, "zone": None}, "sell": {"cells": {}, "zone": None}})
    inzone = defaultdict(list)
    for (g, side, fb, qb), outs in cells.items():
        goods[g][side]["cells"][f"{fb}{qb}"] = _summary(outs)
        if (side, f"{fb}{qb}") in zone:
            inzone[(g, side)] += outs
    for (g, side), outs in inzone.items():
        goods[g][side]["zone"] = _summary(outs)
    return {"generated_at": now.isoformat(), "days": DAYS, "complete": complete, "size_h": SIZE_H,
            "front_buckets_h": list(FRONT), "queue_buckets_h": list(QUEUE),
            "columns": ["n", "fill_24h", "median_hours", "after_6h", "after_24h", "first_unit_hours"],
            "cases": sum(len(v) for v in cells.values()), "table": table, "goods": goods}


def _summary(outs):
    filled = [o for o in outs if o[0]]
    r6 = [o[2] for o in filled if o[2] is not None]; r24 = [o[3] for o in filled if o[3] is not None]
    first = [o[4] for o in outs if o[4] is not None]
    return [len(outs), round(len(filled) / len(outs), 3), round(st.median(o[1] for o in filled), 2) if filled else None,
            round(st.mean(r6), 5) if r6 else None, round(st.mean(r24), 5) if r24 else None,
            round(st.median(first), 2) if first else None]


def write_resting(public_dir, archive_dir, books_dir, payload, now):
    keep = Path(archive_dir) / "resting.json"
    try:
        version = json.loads((Path(public_dir) / "updates.json").read_text(encoding="utf-8")).get("version")
    except (OSError, ValueError):
        version = None
    try:
        body = json.loads(keep.read_text(encoding="utf-8"))
        fresh = (now - datetime.fromisoformat(body["generated_at"]) < REFRESH and body.get("complete")
                 and body.get("size_h") == SIZE_H and (version is None or body.get("game_version") == version))
    except (OSError, ValueError, KeyError):
        body, fresh = None, False
    if not fresh:
        new = build(archive_dir, books_dir, payload, now)
        # a run that read far less history than last time (an archive hiccup) keeps the old table,
        # but is still recorded as done, so it is not retried on every run
        if body is None or body.get("size_h") != SIZE_H or new["cases"] >= 0.5 * body.get("cases", 0):
            body = new | {"game_version": version}
        else:
            body = body | {"game_version": version, "generated_at": now.isoformat(), "kept_previous_table": True}
        keep.parent.mkdir(parents=True, exist_ok=True)
        keep.write_text(json.dumps(body, separators=(",", ":")), encoding="utf-8")
    (Path(public_dir) / "resting.json").write_text(json.dumps(body, separators=(",", ":")), encoding="utf-8")
    return 1
