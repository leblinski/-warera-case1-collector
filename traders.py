"""Who trades well: every player's record over the last 30 days, overall and on each good.

Each player's own trades only (anything labelled for a country, military unit or party is
left out), in time order per good. A sale is matched to that player's earlier buys of the
same good, oldest first; its profit is the sale price over what those units cost, and it
"won" if that is positive. A sale with no earlier buy behind it - stock from their own
factory, or bought before the window - has no cost to judge, so it is counted as unmatched;
a player whose sales are mostly unmatched is labelled a producer rather than ranked as a
trader, or they would look like a genius or a fool at random.

Published:
  traders.json          - the overall table: top players by profit, with win rate and trades
  traders/<good>.json   - everyone with enough activity on the good, their record there, what
                          they still hold and at what cost, and the fills of the players most
                          worth watching (top on this good, and overall top 100 who touched it)
"""
from __future__ import annotations

import gzip
import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

WINDOW_DAYS = 30
MIN_SALES = 10          # a win rate needs this many judged sales
TOP_OVERALL = 100
TOP_PER_GOOD = 20


def hourly(fills):
    """A trader's fills as hourly totals: [hour, bought, avg buy price, sold, avg sell price].
    The whole window in a fraction of the space - a busy trader's newest 200 fills used to
    cover only their last few hours - and each hour keeps the price it actually traded at."""
    h = {}
    for t, side, p, q in fills:
        k = t - t % 3600
        a = h.setdefault(k, [k, 0.0, 0.0, 0.0, 0.0])
        if side == "b":
            a[1] += q; a[2] += p * q
        else:
            a[3] += q; a[4] += p * q
    return [[k, round(a[1], 2), round(a[2] / a[1], 5) if a[1] else None, round(a[3], 2), round(a[4] / a[3], 5) if a[3] else None]
            for k, a in sorted(h.items())]
NEW_TO_GOOD = 3         # fewer trades than this on a good in the window: "new to this good"
PRODUCER_SHARE = 0.5    # over half of sold gold with no buy behind it


# One-off bursts left out of a player's record, by hand: (player id, good, from, to, why). Only
# that player's side of those fills is dropped; whoever traded with them keeps theirs.
EXCLUDED = (
    ("6a8853699ca0ccc6b450efce", "woodenCase", "2026-11-07T19:40:00+00:00", "2026-11-07T20:10:00+00:00",
     "BigDihBandito: 6,167 Wooden Cases swept up to 15 (avg 10.25) and dumped at 6.86 within 20 minutes, a ~21k one-off"),
)
_EXCL = [(pid, good, datetime.fromisoformat(a).timestamp(), datetime.fromisoformat(b).timestamp()) for pid, good, a, b, _ in EXCLUDED]


def _drop_excluded(t, good, s, b):
    for pid, g, a, z in _EXCL:
        if g == good and a <= t <= z:
            if s == pid:
                s = None
            if b == pid:
                b = None
    return s, b


def _personal(tag):
    return tag is None or tag == "?"


def _side(pid, tag, treasury):
    """Whose trade a side counts as: the player's own, or with treasury=True the country it was
    labelled for ('c:<country>'); None when it is not that kind."""
    if treasury:
        return tag if isinstance(tag, str) and tag.startswith("c:") else None
    return pid if _personal(tag) else None


def load_fills(archive_dir, payload, now, days=WINDOW_DAYS, treasury=False):
    """[(t, good, price, qty, seller, buyer)] personal sides only (None where not personal), or
    with treasury=True the sides labelled for a country, as 'c:<country>'."""
    out = []
    first = (now.date() - timedelta(days=days)).isoformat()
    last_archived = None
    for path in sorted((Path(archive_dir) / "trades").glob("*.json.gz")):
        day = path.name[:10]
        if day < first:
            continue
        last_archived = day
        with gzip.open(path, "rt", encoding="utf-8") as h:
            rec = json.load(h)
        cols = {c: i for i, c in enumerate(rec["columns"])}
        items, users = rec["items"], rec["users"]
        midnight = int(datetime.fromisoformat(day + "T00:00:00+00:00").timestamp())
        sf, bf = cols.get("seller_for"), cols.get("buyer_for")
        for r in rec["sales"]:
            if not 0 <= r[cols["item"]] < len(items):
                continue
            s = users[r[cols["seller"]]] if 0 <= r[cols["seller"]] < len(users) else None
            b = users[r[cols["buyer"]]] if 0 <= r[cols["buyer"]] < len(users) else None
            s = _side(s, r[sf] if sf is not None and len(r) > sf else None, treasury)
            b = _side(b, r[bf] if bf is not None and len(r) > bf else None, treasury)
            t, good = midnight + r[cols["second_of_day"]], items[r[cols["item"]]]
            if not treasury:
                s, b = _drop_excluded(t, good, s, b)
            out.append((t, good, float(r[cols["unit_price"]]), float(r[cols["quantity"]]), s, b))
    # Whatever the archive does not hold yet comes from the rolling cache: today, mostly.
    after = (datetime.fromisoformat(last_archived + "T00:00:00+00:00") + timedelta(days=1)).timestamp() if last_archived else 0
    for code, row in payload.get("commodities", {}).items():
        for t in row.get("trades") or []:
            ts = datetime.fromisoformat(t["sold_at"].replace("Z", "+00:00")).timestamp()
            if ts < after:
                continue
            s = _side(t.get("seller_id"), t.get("seller_for", "?"), treasury)
            b = _side(t.get("buyer_id"), t.get("buyer_for", "?"), treasury)
            if not treasury:
                s, b = _drop_excluded(int(ts), code, s, b)
            out.append((int(ts), code, float(t["unit_price"]), float(t["quantity"]), s, b))
    out.sort(key=lambda f: f[0])
    return out


CASES = ("case1", "case2")


def openings(archive_dir, first_day):
    """[(unix time, case, player, n)]: Case I and II a player opened, from the cases archive (since
    1 Dec 2026), at the end of the hour they happened in where kept (from 6 Dec), else at the end of
    the day - never before the buy that supplied them."""
    out = []
    try:                    # single players' openings fetched from the game, one-off (backfill.json)
        back = json.loads((Path(archive_dir) / "cases" / "backfill.json").read_text()).get("players") or {}
    except (OSError, ValueError):
        back = {}
    for pid, b in back.items():
        for case in CASES:
            for day, by_hour in (b.get(case) or {}).items():
                if first_day <= day < b["until"]:
                    midnight = int(datetime.fromisoformat(day + "T00:00:00+00:00").timestamp())
                    out.extend((midnight + int(hr) * 3600 + 3599, case, pid, m) for hr, m in by_hour.items())
    for path in sorted((Path(archive_dir) / "cases").glob("*.json.gz")):
        day = path.name[:10]
        if day < first_day:
            continue
        try:
            with gzip.open(path, "rt", encoding="utf-8") as h:
                players = json.load(h).get("players") or {}
        except (OSError, ValueError):
            continue
        midnight = int(datetime.fromisoformat(day + "T00:00:00+00:00").timestamp())
        for pid, p in players.items():
            hours = p.get("oh") or {}
            for case, n in (p.get("o") or {}).items():
                if case in (back.get(pid) or {}) and day < back[pid]["until"]:
                    continue                                  # the backfill has this day
                by_hour = hours.get(case) or {}
                for hr, m in by_hour.items():
                    out.append((midnight + int(hr) * 3600 + 3599, case, pid, m))
                rest = n - sum(by_hour.values())
                if rest > 0:
                    out.append((midnight + 86399, case, pid, rest))
    out.sort(key=lambda o: o[0])
    return out


def score(fills, daily=None, sales=None, opens=None):
    """Per (player, good) and per player: profit, wins, sales, trades, holdings. `sales`, when
    given, collects every judged sale as (player, unix time, profit). `opens` (from openings()):
    a case opened uses up the player's oldest buy of it, as a sale would, but makes no profit -
    so a later sale is not matched to a case that was opened."""
    rec = defaultdict(lambda: {"lots": [], "profit": 0.0, "wins": 0, "sales": 0, "trades": 0, "bq": 0.0, "bg": 0.0,
                               "sq": 0.0, "sg": 0.0, "unmatched_g": 0.0, "fills": [], "opened": 0.0})
    ops, oi = opens or [], 0

    def open_until(t):
        # Openings up to time t use up the oldest buys of that case; openings with nothing bought
        # left are drops or cases from before the window, and change nothing.
        nonlocal oi
        while oi < len(ops) and ops[oi][0] <= t:
            _, case, pid, n = ops[oi]; oi += 1
            r = rec.get((pid, case))
            while r and n > 1e-9 and r["lots"]:
                lot = r["lots"][0]; k = min(n, lot[0]); lot[0] -= k; n -= k; r["opened"] += k
                if lot[0] <= 1e-9:
                    r["lots"].pop(0)

    for t, good, p, q, s, b in fills:
        open_until(t)
        if s and b and s == b:
            continue
        if b:
            r = rec[(b, good)]
            r["lots"].append([q, p]); r["trades"] += 1; r["bq"] += q; r["bg"] += q * p; r["fills"].append((t, "b", p, q))
        if s:
            r = rec[(s, good)]
            r["trades"] += 1; r["sq"] += q; r["sg"] += q * p; r["fills"].append((t, "s", p, q))
            need, cost, matched = q, 0.0, 0.0
            while need > 1e-9 and r["lots"]:
                lot = r["lots"][0]; k = min(need, lot[0])
                cost += k * lot[1]; matched += k; lot[0] -= k; need -= k
                if lot[0] <= 1e-9:
                    r["lots"].pop(0)
            r["unmatched_g"] += need * p
            if matched >= q * 0.5:
                gain = matched * p - cost
                r["profit"] += gain; r["sales"] += 1; r["wins"] += gain > 0
                if daily is not None:   # realised profit by the UTC day of the sale
                    d = daily.setdefault(s, {}); day = datetime.fromtimestamp(t, timezone.utc).date().isoformat()
                    d[day] = d.get(day, 0.0) + gain
                if sales is not None:
                    sales.append((s, t, gain))
    open_until(float("inf"))
    per_good, overall = defaultdict(dict), defaultdict(lambda: {"profit": 0.0, "wins": 0, "sales": 0, "trades": 0,
                                                                  "goods": 0, "volume": 0.0, "sg": 0.0, "unmatched_g": 0.0})
    for (pid, good), r in rec.items():
        hold_q = sum(l[0] for l in r["lots"]); hold_c = sum(l[0] * l[1] for l in r["lots"])
        per_good[good][pid] = r | {"hold_q": hold_q, "hold_cost": hold_c / hold_q if hold_q else None}
        o = overall[pid]
        o["profit"] += r["profit"]; o["wins"] += r["wins"]; o["sales"] += r["sales"]; o["trades"] += r["trades"]
        o["goods"] += 1; o["volume"] += r["bg"] + r["sg"]; o["sg"] += r["sg"]; o["unmatched_g"] += r["unmatched_g"]
    return per_good, overall


def _row(pid, r, extra=None):
    out = {"id": pid, "profit": round(r["profit"], 2), "wins": r["wins"], "sales": r["sales"], "trades": r["trades"],
           "win_rate": round(r["wins"] / r["sales"], 3) if r["sales"] >= MIN_SALES else None,
           "producer": bool(r["sg"] and r["unmatched_g"] / r["sg"] > PRODUCER_SHARE)}
    return out | (extra or {})


def build(archive_dir, payload, now, daily=None, sales=None):
    fills = load_fills(archive_dir, payload, now)
    first = (now.date() - timedelta(days=WINDOW_DAYS)).isoformat()
    per_good, overall = score(fills, daily, sales, openings(archive_dir, first))
    ranked = sorted(overall.items(), key=lambda kv: kv[1]["profit"], reverse=True)
    rank = {pid: i + 1 for i, (pid, o) in enumerate(ranked)}
    top_ids = {pid for pid, _ in ranked[:TOP_OVERALL]}
    stamp = now.isoformat()
    head = {"generated_at": stamp, "window_days": WINDOW_DAYS, "min_sales": MIN_SALES, "new_to_good": NEW_TO_GOOD,
            "fills_read": len(fills),
            "from": datetime.fromtimestamp(fills[0][0], timezone.utc).isoformat() if fills else None}
    # Everyone with a few trades, compact, so a page can rank any player over the month - not
    # just the top 300 - without downloading a month of fills.
    everyone = head | {"players": len(overall), "columns": ["id", "profit", "wins", "sales", "trades", "goods", "volume", "producer"],
                       "rows": [[pid, round(o["profit"], 2), o["wins"], o["sales"], o["trades"], o["goods"], round(o["volume"]),
                                 1 if (o["sg"] and o["unmatched_g"] / o["sg"] > PRODUCER_SHARE) else 0]
                                for pid, o in ranked if o["trades"] >= 3]}
    overall_feed = head | {"players": len(overall), "top": [
        _row(pid, o, {"rank": rank[pid], "goods": o["goods"], "volume": round(o["volume"], 2)}) for pid, o in ranked[:300]]}
    goods = {}
    for good, players in per_good.items():
        rows = sorted(players.items(), key=lambda kv: kv[1]["profit"], reverse=True)
        keep = [(pid, r) for pid, r in rows if r["trades"] >= 2 or pid in top_ids][:300]
        watch = {pid for pid, _ in rows[:TOP_PER_GOOD]} | (top_ids & set(players))
        goods[good] = head | {"item_code": good, "traders": [
            _row(pid, r, {"rank_overall": rank.get(pid), "bought": round(r["bq"], 3), "sold": round(r["sq"], 3),
                          "hold_q": round(r["hold_q"], 3), "hold_cost": r["hold_cost"] and round(r["hold_cost"], 6)})
            for pid, r in keep],
            "hours_columns": ["t", "bought", "buy_price", "sold", "sell_price"],
            "hours": {pid: hourly(players[pid]["fills"]) for pid in watch}}
    return overall_feed, goods, everyone


def write_traders(public_dir, archive_dir, payload, now, daily=None, sales=None):
    overall, goods, everyone = build(archive_dir, payload, now, daily, sales)
    pub = Path(public_dir)
    (pub / "traders_all.json").parent.mkdir(parents=True, exist_ok=True)
    (pub / "traders_all.json").write_text(json.dumps(everyone, separators=(",", ":")), encoding="utf-8")
    (pub / "traders").mkdir(parents=True, exist_ok=True)
    (pub / "traders.json").write_text(json.dumps(overall, separators=(",", ":")), encoding="utf-8")
    for good, body in goods.items():
        (pub / "traders" / f"{good}.json").write_text(json.dumps(body, separators=(",", ":")), encoding="utf-8")
    return 2 + len(goods)
