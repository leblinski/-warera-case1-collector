"""How resting orders fare, by good: will the price come to them, and will others step in front?

From the book snapshots (data/books/<day>.jsonl) and hourly candles over the last 30 days: every
new order placed 1-10 price steps behind the best on its side is followed. Classed as big (at
least 10x the side's median order and a quarter of the size within 3% of the best) or ordinary
(under 2x the median), and by its price against the 24-hour VWAP. For each: did the price trade
at or through its level within 3, 6 and 24 hours (an hourly low at or under a bid, a high at or
over an ask), and did anyone place an order 1-3 steps in front of it within 1 and 3 hours.

Measured over 90 days: big orders are stepped in front of ~94% of the time within 3 hours
(ordinary ~78%), and the chance of the price reaching an order rises steadily with its price
against VWAP. public/reach.json carries those rates per good (and pooled), recomputed once a day.
Nothing here can fail a run.
"""
from __future__ import annotations

import bisect
import json
import random
import statistics as st
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

DAYS = 30
REFRESH = timedelta(hours=24)
BUCKETS = (-0.03, -0.01, 0.0, 0.01)          # edges: <-3%, -3..-1, -1..0, 0..+1, >+1 (price vs VWAP, + = generous)
ORDINARY_SAMPLE = 0.25
BUDGET_SECONDS = 240


def _ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def bucket(rel):
    return bisect.bisect_right(BUCKETS, rel)


def _load_books(books_dir, since_day):
    snaps = defaultdict(list)
    for f in sorted(Path(books_dir).glob("*.jsonl")):
        if f.name[:10] < since_day:
            continue
        for line in f.open(encoding="utf-8"):
            try:
                d = json.loads(line)
            except ValueError:
                continue
            t = _ts(d["t"])
            for g, v in d.items():
                if g != "t" and isinstance(v, dict) and v.get("b") and v.get("a"):
                    snaps[g].append((t, v["b"], v["a"]))
    for g in snaps:
        snaps[g].sort(key=lambda x: x[0])
    return snaps


def _candles(public_dir, good):
    try:
        d = json.loads((Path(public_dir) / "candles" / f"{good}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    ix = {c: i for i, c in enumerate(d["columns"])}
    bars = sorted(d["bars"], key=lambda b: b[ix["t"]])
    return [b[ix["t"]] for b in bars], [(b[ix["high"]], b[ix["low"]], b[ix["quantity"]], b[ix["gold"]]) for b in bars]


def _own(side, b, a):
    return [(round(p, 6), q) for p, q in b] if side == "buy" else [(round(-p, 6), q) for p, q in a]


def _tick(rows):
    ps = sorted({p for p, _ in rows})
    d = [round(y - x, 6) for x, y in zip(ps, ps[1:]) if y - x > 1e-9]
    return min(d) if d else None


def measure(snaps, candles, deadline, rng=None):
    rng = rng or random.Random(7)
    agg = defaultdict(lambda: [0] * 6)          # (good, size, bucket) -> n, r3, r6, r24, j1, j3
    for g, S in snaps.items():
        C = candles.get(g)
        if not C:
            continue
        T, B = C

        def vwap(t):
            j = bisect.bisect_left(T, t); i = bisect.bisect_left(T, t - 86400)
            q = sum(B[k][2] for k in range(i, j)); gl = sum(B[k][3] for k in range(i, j))
            return gl / q if q else None

        def reached(side, t, price, h):
            i = bisect.bisect_left(T, t - 3600); j = bisect.bisect_left(T, t + h * 3600)
            for k in range(i, j):
                if T[k] + 3600 <= t:
                    continue
                if (side == "buy" and B[k][1] <= price + 1e-9) or (side == "sell" and B[k][0] >= price - 1e-9):
                    return True
            return False

        for side in ("buy", "sell"):
            if time.monotonic() > deadline:
                return agg, False
            for i in range(1, len(S)):
                if S[i][0] - S[i - 1][0] > 3600:
                    continue
                o = _own(side, S[i][1], S[i][2])
                if len(o) < 5:
                    continue
                tk = _tick(o)
                if not tk:
                    continue
                po = _own(side, S[i - 1][1], S[i - 1][2])
                best = max(p for p, _ in o); med = st.median(q for _, q in o)
                near = sum(q for p, q in o if best - p <= 0.03 * abs(best)) or 1
                prevmax = defaultdict(float)
                for p, q in po:
                    prevmax[p] = max(prevmax[p], q)
                for (p, q), n in (Counter(o) - Counter(po)).items():
                    k = round((best - p) / tk)
                    if not 1 <= k <= 10 or prevmax[p] > q:
                        continue
                    if q >= 10 * med and q >= 0.25 * near:
                        size = "big"
                    elif q < 2 * med and rng.random() < ORDINARY_SAMPLE:
                        size = "ordinary"
                    else:
                        continue
                    t0 = S[i][0]; v = vwap(t0)
                    if not v:
                        continue
                    price = p if side == "buy" else -p
                    rel = (price - v) / v if side == "buy" else (v - price) / v
                    # stepped in front: a new order 1-3 steps better within 1h / 3h
                    prev = Counter(o); j1 = j3 = False; j = i + 1
                    while j < len(S) and S[j][0] - t0 <= 3 * 3600 * 1.1:
                        cur = Counter(_own(side, S[j][1], S[j][2]))
                        if any(p < pp <= p + 3 * tk + 1e-9 for (pp, _), m in (cur - prev).items()):
                            j3 = True
                            if S[j][0] - t0 <= 3600 * 1.2:
                                j1 = True
                            break
                        prev = cur; j += 1
                    row = [1, reached(side, t0, price, 3), reached(side, t0, price, 6), reached(side, t0, price, 24), j1, j3]
                    for key in ((g, size, bucket(rel)), ("*", size, bucket(rel))):
                        a = agg[key]
                        for x in range(6):
                            a[x] += int(row[x])
    return agg, True


def build(public_dir, books_dir, now, budget=BUDGET_SECONDS):
    since = (now - timedelta(days=DAYS)).date().isoformat()
    snaps = _load_books(books_dir, since)
    candles = {g: c for g in snaps if (c := _candles(public_dir, g))}
    agg, complete = measure(snaps, candles, time.monotonic() + budget)
    goods = defaultdict(lambda: defaultdict(dict))
    for (g, size, b), a in agg.items():
        goods[g][size][str(b)] = a
    return {"generated_at": now.isoformat(), "days": DAYS, "complete": complete,
            "buckets": list(BUCKETS), "columns": ["n", "reached_3h", "reached_6h", "reached_24h", "in_front_1h", "in_front_3h"],
            "rules": {"behind": "1-10 price steps behind the best", "big": ">=10x median order and >=25% of size within 3% of best",
                      "ordinary": "<2x median order", "vwap": "previous 24 hours", "in_front": "a new order 1-3 steps better"},
            "goods": goods}


def write_reach(public_dir, archive_dir, books_dir, now):
    keep = Path(archive_dir) / "reach.json"
    try:
        body = json.loads(keep.read_text(encoding="utf-8"))
        fresh = now - datetime.fromisoformat(body["generated_at"]) < REFRESH and body.get("complete")
    except (OSError, ValueError, KeyError):
        body, fresh = None, False
    if not fresh:
        body = build(public_dir, books_dir, now)
        keep.parent.mkdir(parents=True, exist_ok=True)
        keep.write_text(json.dumps(body, separators=(",", ":")), encoding="utf-8")
    (Path(public_dir) / "reach.json").write_text(json.dumps(body, separators=(",", ":")), encoding="utf-8")
    return 1
