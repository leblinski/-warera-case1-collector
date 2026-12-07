"""Thin books: per good and side, how much usually sits close to the best price, and whether a
thinner-than-usual top of the book has come before the price moving.

Backtest over the last 14 days of book snapshots (data/books, the top 100 orders a side, about
every 15 minutes) and trades. For each snapshot and side: the units within 1% and within 2% of
the best price. The outcome is the best price moving against that side by 1%+ within 6 hours:
the best buy falling for the buy side, the best sell rising for the sell side.

Per good and side, the band (1% or 2%) that warns better is kept. "Better" means the higher AUC:
the chance that a snapshot followed by a move was thinner than one that was not. Measured on
7 Dec 2026, 1% wins for most goods. Iron's buy side within 1% scored 0.98, and when it was in
its bottom tenth the price fell 1%+ within 6 h about 9x as often as usual. Dividing by the units
traded into that side per hour (hours of cover) added little over the plain units, so the plain
units are what the band's usual range is given in; flow_h is published for context.

Published per good and side: band, its usual range (p10/p25/p50/p90 of the units within it),
flow_h (units sold into the buy side / bought from the sell side per hour), base (how often a
move followed any snapshot), p_thin (how often one followed a snapshot below p10), lift
(p_thin / base) and auc. The suite's alerts use it: "Iron buy side thin" fires when the units
within the band fall below p10.

Recomputed once a day; public/thin.json. Nothing here can fail a run.
"""
from __future__ import annotations

import bisect
import json
import time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

DAYS = 14
BANDS = (0.01, 0.02)
HORIZON = 6 * 3600
MOVE = 0.01
LOW = 0.10                   # "thin": the bottom tenth of a good's own readings
MIN_SNAPS = 200              # about two days of snapshots
REFRESH = timedelta(hours=24)
BUDGET_SECONDS = 120


def _depth(side, best, band, buy):
    lim = best * (1 - band) if buy else best * (1 + band)
    return sum(q for p, q in side if (p >= lim - 1e-12 if buy else p <= lim + 1e-12))


def _q(srt, p):
    return srt[int(p * (len(srt) - 1))] if srt else None


def _auc(sig, ev):
    """The chance that a snapshot followed by a move read lower than one that was not (ties half)."""
    neg = sorted(s for s, e in zip(sig, ev) if not e)
    pos = [s for s, e in zip(sig, ev) if e]
    if not pos or not neg:
        return None
    tot = 0.0
    for s in pos:
        lo, hi = bisect.bisect_left(neg, s), bisect.bisect_right(neg, s)
        tot += (len(neg) - hi) + 0.5 * (hi - lo)
    return tot / (len(pos) * len(neg))


def _num(x):
    return round(x) if x >= 100 else round(x, 2)


def measure(S, trades):
    """S: [(t, bids, asks)] oldest first, each side [(price, qty)] best first. trades: [(t, price, qty)]."""
    mt = [s[0] for s in S]
    mids = [(s[1][0][0] + s[2][0][0]) / 2 for s in S]
    into = {"buy": 0.0, "sell": 0.0}
    for t, p, q in trades:
        i = bisect.bisect_right(mt, t) - 1
        if 0 <= i and t - mt[i] < 3600:     # side from the mid of the snapshot just before it
            into["buy" if p <= mids[i] else "sell"] += q
    hours = max((mt[-1] - mt[0]) / 3600, 1)
    out = {}
    for side, buy in (("buy", True), ("sell", False)):
        rows = []
        for k, (t, b, a) in enumerate(S):
            book = b if buy else a
            best = book[0][0]
            ev, j, seen = False, k + 1, False
            while j < len(S) and S[j][0] <= t + HORIZON:
                nb = (S[j][1] if buy else S[j][2])[0][0]
                if nb <= best * (1 - MOVE) if buy else nb >= best * (1 + MOVE):
                    ev = True
                    break
                j += 1
            if not ev and S[-1][0] < t + HORIZON:
                continue                              # not enough future yet
            rows.append((ev, [_depth(book, best, x, buy) for x in BANDS]))
        if len(rows) < MIN_SNAPS:
            continue
        ev = [r[0] for r in rows]
        base = sum(ev) / len(ev)
        per = []
        for i, band in enumerate(BANDS):
            sig = [r[1][i] for r in rows]
            srt = sorted(sig)
            cut = _q(srt, LOW)
            low = [e for s, e in zip(sig, ev) if s <= cut]
            p_thin = sum(low) / len(low) if low else 0.0
            per.append({"band": band, "auc": _auc(sig, ev), "p_thin": p_thin, "lift": p_thin / base if base else None,
                        "range": [_num(_q(srt, p)) for p in (0.10, 0.25, 0.50, 0.90)]})
        # the band that warns better; 1% unless 2% is clearly ahead (it is the tighter, quicker read)
        pick = per[0] if (per[0]["auc"] or 0) + 0.01 >= (per[1]["auc"] or 0) else per[1]
        out[side] = {"band": pick["band"], "p10": pick["range"][0], "p25": pick["range"][1], "p50": pick["range"][2],
                     "p90": pick["range"][3], "flow_h": _num(into[side] / hours), "n": len(rows), "base": round(base, 3),
                     "p_thin": round(pick["p_thin"], 3), "lift": round(pick["lift"], 2) if pick["lift"] is not None else None,
                     "auc": round(pick["auc"], 3) if pick["auc"] is not None else None,
                     "other": {"band": (o := per[1] if pick is per[0] else per[0])["band"],
                               "auc": round(o["auc"], 3) if o["auc"] is not None else None,
                               "lift": round(o["lift"], 2) if o["lift"] is not None else None}}
    return out


def build(archive_dir, books_dir, payload, now, budget=BUDGET_SECONDS):
    import reach
    import traders
    deadline = time.monotonic() + budget
    snaps = reach._load_books(books_dir, (now - timedelta(days=DAYS)).date().isoformat())
    tape = defaultdict(list)
    for t, g, p, q, _, _ in traders.load_fills(archive_dir, payload, now, days=DAYS + 1):
        tape[g].append((t, p, q))
    goods, complete = {}, True
    for g in sorted(snaps):
        if time.monotonic() > deadline:
            complete = False
            break
        S = [(t, sorted(b, key=lambda x: -x[0]), sorted(a, key=lambda x: x[0])) for t, b, a in snaps[g] if b and a]
        if len(S) < MIN_SNAPS:
            continue
        r = measure(S, tape.get(g, []))
        if r:
            goods[g] = r
    return {"generated_at": now.isoformat(), "days": DAYS, "horizon_h": HORIZON // 3600, "move": MOVE, "low": LOW,
            "complete": complete, "goods": goods}


def write_thin(public_dir, archive_dir, books_dir, payload, now):
    keep = Path(archive_dir) / "thin.json"
    try:
        body = json.loads(keep.read_text(encoding="utf-8"))
        fresh = now - datetime.fromisoformat(body["generated_at"]) < REFRESH and body.get("complete")
    except (OSError, ValueError, KeyError):
        body, fresh = None, False
    if not fresh:
        new = build(archive_dir, books_dir, payload, now)
        # a run that read far less history than last time (an archive hiccup) keeps the old table
        if body is None or len(new["goods"]) >= 0.5 * len(body.get("goods", {})):
            body = new
        else:
            body = body | {"generated_at": now.isoformat(), "kept_previous_table": True}
        keep.parent.mkdir(parents=True, exist_ok=True)
        keep.write_text(json.dumps(body, separators=(",", ":")), encoding="utf-8")
    (Path(public_dir) / "thin.json").write_text(json.dumps(body, separators=(",", ":")), encoding="utf-8")
    return 1
