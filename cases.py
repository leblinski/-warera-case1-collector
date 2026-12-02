"""Case openings, dismantles and crafts: what Case I and Case II pay out, where the gear goes
and where the scraps go.

The game logs each as a transaction: openCase (who, which case, the exact piece and its
rolls), dismantleItem (the piece and the scraps it gave) and craftItem (the piece made and
the scraps it took). About 6,000 openings, 11,000 dismantles and 900 crafts an hour, so the
raw rows are not kept: each run reads what is new since the last one, newest first, and
folds it into day totals (data/archive/cases/<day>.json.gz, committed):

  open    {case: {code: {roll: n}}}             every piece each case gave, by its rolls
  dis     {code: [pieces, scraps]}               dismantled
  craft   {code: [pieces, scraps]}               crafted (scraps only; steel by the recipe)
  craftr  {code: {roll: n}}                      the rolls crafted pieces came out with
  players {id: {"o": {case: n}, "oc": {code: n}, "d": {code: n}, "ds": scraps,
                "c": {code: n}, "cs": scraps}}

Toolboxes are left out. Coverage starts when this began; if a run cannot read all the way
back to the last one (time or page cap), the gap is recorded rather than guessed.

public/cases.json, rewritten every run, values it all at today's prices: a piece at the
collector's own price for its rolls (gear.json's), a case at its market price, scraps and
steel at theirs. Nothing here can fail a run.
"""
from __future__ import annotations

import gzip
import json
import time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

CASES = ("case1", "case2")
STREAMS = (("case1", {"transactionType": "openCase", "itemCode": "case1"}),
           ("case2", {"transactionType": "openCase", "itemCode": "case2"}),
           ("dis", {"transactionType": "dismantleItem"}),
           ("craft", {"transactionType": "craftItem"}))
LIMIT = 100
MAX_PAGES = 60            # per stream per run; ~6,000 rows, an hour of dismantles
FIRST_PAGES = 5           # a cold start reads only the last few minutes rather than backfill
BUDGET_SECONDS = 150
WINDOWS = (7, 30)
WEAPON = {"knife": 1, "gun": 2, "rifle": 3, "sniper": 4, "tank": 5, "jet": 6}
STEEL = lambda t: 2 ** (t - 1)


def tier_of(code):
    if code in WEAPON:
        return WEAPON[code]
    return int(code[-1]) if code and code[-1].isdigit() else None


def roll_key(skills):
    return ",".join(f"{k}={skills[k]}" for k in sorted(skills or {}))


def _ts(v):
    return datetime.fromisoformat(v.replace("Z", "+00:00"))


def _new_day():
    return {"open": {}, "dis": {}, "craft": {}, "craftr": {}, "players": {}}


def _player(day, pid):
    return day["players"].setdefault(pid, {})


def fold(day, stream, raw):
    """One transaction into its day's totals."""
    item = raw.get("item") or {}
    code, pid = item.get("code"), raw.get("buyerId") or raw.get("sellerId")
    if not code:
        return
    if stream in CASES:
        rolls = day["open"].setdefault(stream, {}).setdefault(code, {})
        k = roll_key(item.get("skills"))
        rolls[k] = rolls.get(k, 0) + 1
        if pid:
            p = _player(day, pid)
            p.setdefault("o", {})[stream] = p.get("o", {}).get(stream, 0) + 1
            p.setdefault("oc", {})[code] = p.get("oc", {}).get(code, 0) + 1
        return
    scraps = float(raw.get("quantity") or 0) if raw.get("itemCode") == "scraps" else 0.0
    key, pk, sk = ("dis", "d", "ds") if stream == "dis" else ("craft", "c", "cs")
    a = day[key].setdefault(code, [0, 0.0])
    a[0] += 1; a[1] += scraps
    if key == "craft":
        r = day.setdefault("craftr", {}).setdefault(code, {})
        k = roll_key(item.get("skills")); r[k] = r.get(k, 0) + 1
    if pid:
        p = _player(day, pid)
        p.setdefault(pk, {})[code] = p.get(pk, {}).get(code, 0) + 1
        p[sk] = p.get(sk, 0.0) + scraps


def read_stream(call, params, last, deadline, max_pages=MAX_PAGES):
    """Rows newer than `last` ({"at": iso, "ids": [...]}), newest first, and the new marker.

    Stops at the first row at or before the last one seen. Returns (rows, marker, complete)."""
    last_at = _ts(last["at"]) if last and last.get("at") else None
    seen = set((last or {}).get("ids") or [])
    rows, cursor, complete = [], None, False
    pages = max_pages if last_at else FIRST_PAGES
    for _ in range(pages):
        if time.monotonic() > deadline:
            break
        q = dict(params, limit=LIMIT)
        if cursor:
            q["cursor"] = cursor
        data = call("transaction.getPaginatedTransactions", q) or {}
        items, cursor = data.get("items") or [], data.get("nextCursor")
        done = False
        for raw in items:
            at = _ts(raw["createdAt"])
            if last_at and (at < last_at or (at == last_at and raw.get("_id") in seen) or raw.get("_id") in seen):
                done = True
                break
            rows.append(raw)
        if done or not cursor:
            complete = True
            break
    if not last_at:
        complete = True                       # a cold start does not claim to have a past
    if rows:
        top = _ts(rows[0]["createdAt"])
        ids = [r.get("_id") for r in rows if _ts(r["createdAt"]) >= top - timedelta(seconds=5)]
        marker = {"at": rows[0]["createdAt"], "ids": ids[:200]}
    else:
        marker = last
    return rows, marker, complete


def _load_day(store, day):
    try:
        with gzip.open(store / f"{day}.json.gz", "rt", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return _new_day()


def _save_day(store, day, body):
    with gzip.open(store / f"{day}.json.gz", "wt", encoding="utf-8") as f:
        json.dump(body, f, separators=(",", ":"), sort_keys=True)


def collect(call, archive_dir, now, budget=BUDGET_SECONDS):
    store = Path(archive_dir) / "cases"
    store.mkdir(parents=True, exist_ok=True)
    state_path = store / "state.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {"streams": {}, "gaps": [], "since": now.isoformat()}
    deadline = time.monotonic() + budget
    days, read = {}, {}
    for name, params in STREAMS:
        last = state["streams"].get(name)
        try:
            rows, marker, complete = read_stream(call, params, last, deadline)
        except Exception as exc:  # a stream the game will not serve this run: try next run
            read[name] = f"error: {exc}"[:120]
            continue
        for raw in rows:
            day = raw["createdAt"][:10]
            body = days.get(day) or days.setdefault(day, _load_day(store, day))
            fold(body, name, raw)
        if not complete and last and rows:
            state["gaps"].append([name, last.get("at"), rows[-1]["createdAt"]])
        state["streams"][name] = marker
        read[name] = len(rows)
    for day, body in days.items():
        _save_day(store, day, body)
    state["gaps"] = state["gaps"][-200:]
    state["checked_at"] = now.isoformat()
    state_path.write_text(json.dumps(state, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    return state, read


# ---- valuing and publishing ---------------------------------------------------------------

def gear_value(gear, code, roll):
    """Today's price for a piece with these rolls: its own price if it trades, else the item's level."""
    g = (gear or {}).get(code) or {}
    r = (g.get("rolls") or {}).get(roll) or {}
    v = r.get("price") if r.get("price") is not None else g.get("level")
    return float(v) if v is not None else None


def _merge_days(store, first, last):
    tot = _new_day()
    covered = []
    for f in sorted(store.glob("*.json.gz")):
        day = f.name[:10]
        if not (first <= day <= last):
            continue
        covered.append(day)
        d = _load_day(store, day)
        for case, codes in d["open"].items():
            for code, rolls in codes.items():
                t = tot["open"].setdefault(case, {}).setdefault(code, {})
                for k, n in rolls.items():
                    t[k] = t.get(k, 0) + n
        for key in ("dis", "craft"):
            for code, (n, s) in d[key].items():
                a = tot[key].setdefault(code, [0, 0.0]); a[0] += n; a[1] += s
        for code, rolls in (d.get("craftr") or {}).items():
            t = tot["craftr"].setdefault(code, {})
            for k, n in rolls.items():
                t[k] = t.get(k, 0) + n
        for pid, p in d["players"].items():
            q = tot["players"].setdefault(pid, {})
            for k in ("o", "oc", "d", "c"):
                for code, n in (p.get(k) or {}).items():
                    q.setdefault(k, {})[code] = q.get(k, {}).get(code, 0) + n
            for k in ("ds", "cs"):
                q[k] = q.get(k, 0.0) + (p.get(k) or 0.0)
    return tot, covered


def _scrap_trades(payload, since):
    """Scraps each player sold and bought on the market since `since`, from the collector's fills."""
    sold, bought = defaultdict(float), defaultdict(float)
    for t in (payload.get("commodities", {}).get("scraps", {}).get("trades") or []):
        if _ts(t["sold_at"]) < since:
            continue
        q = float(t.get("quantity") or 0)
        if t.get("seller_id") and t.get("seller_for") in (None, "?"):
            sold[t["seller_id"]] += q
        if t.get("buyer_id") and t.get("buyer_for") in (None, "?"):
            bought[t["buyer_id"]] += q
    return sold, bought


def build(archive_dir, payload, gear, now):
    store = Path(archive_dir) / "cases"
    try:
        state = json.loads((store / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    com = payload.get("commodities", {})
    price = {c: com.get(c, {}).get("price") for c in ("case1", "case2", "scraps", "steel")}
    out = {"generated_at": now.isoformat(), "since": state.get("since"), "gaps": state.get("gaps", [])[-20:],
           "prices": price, "windows": {}}
    for w in WINDOWS:
        first = (now - timedelta(days=w - 1)).date().isoformat()
        tot, covered = _merge_days(store, first, now.date().isoformat())
        sold_scr, bought_scr = _scrap_trades(payload, now - timedelta(days=w))
        val_cache = {}

        def value(code, roll):
            k = (code, roll)
            if k not in val_cache:
                val_cache[k] = gear_value(gear, code, roll)
            return val_cache[k]

        payouts = {}
        code_value = {}                     # average value of a piece of each code from cases
        for case, codes in tot["open"].items():
            n = sum(sum(r.values()) for r in codes.values())
            total, priced, by_tier, best = 0.0, 0, defaultdict(int), []
            items = {}
            for code, rolls in codes.items():
                cn, cv = sum(rolls.values()), 0.0
                by_tier[str(tier_of(code))] += cn
                for roll, m in rolls.items():
                    v = value(code, roll)
                    if v is not None:
                        total += v * m; priced += m; cv += v * m
                        best.append((v, code, roll, m))
                items[code] = [cn, round(cv / cn, 4) if cn else None]
                code_value[code] = cv / cn if cn else None
            best.sort(reverse=True)
            avg = total / priced if priced else None
            payouts[case] = {"opened": n, "priced": priced, "avg_value": avg and round(avg, 4),
                             "case_price": price.get(case) and round(price[case], 4),
                             "ev": avg is not None and price.get(case) and round(avg - price[case], 4) or None,
                             "by_tier": dict(by_tier), "items": items,
                             "best": [[c, r, round(v, 3), m] for v, c, r, m in best[:10]]}
        scr, stl = price.get("scraps") or 0.0, price.get("steel") or 0.0
        craft_value = {}                    # average value of a crafted piece of each code
        for code, rolls in tot["craftr"].items():
            vs = [(value(code, k), m) for k, m in rolls.items()]
            n = sum(m for v, m in vs if v is not None)
            craft_value[code] = sum(v * m for v, m in vs if v is not None) / n if n else None
        dis = {code: [n, round(s)] for code, (n, s) in tot["dis"].items()}
        craft = {code: [n, round(s), craft_value.get(code) and round(craft_value[code], 4)] for code, (n, s) in tot["craft"].items()}
        players = []
        for pid, p in tot["players"].items():
            o1, o2 = (p.get("o") or {}).get("case1", 0), (p.get("o") or {}).get("case2", 0)
            got = sum((code_value.get(c) or 0) * n for c, n in (p.get("oc") or {}).items())
            cost = o1 * (price.get("case1") or 0) + o2 * (price.get("case2") or 0)
            dn, ds = sum((p.get("d") or {}).values()), p.get("ds", 0.0)
            cn, cs = sum((p.get("c") or {}).values()), p.get("cs", 0.0)
            steel = sum(STEEL(tier_of(c) or 1) * n for c, n in (p.get("c") or {}).items())
            made = sum((craft_value.get(c) or 0) * n for c, n in (p.get("c") or {}).items())
            mat = cs * scr + steel * stl
            players.append([pid, o1, o2, round(got, 2), round(cost, 2), round(got - cost, 2) if (o1 or o2) else 0,
                            dn, round(ds), cn, round(cs), round(steel), round(made, 2), round(mat, 2),
                            round(made - mat, 2) if cn else 0,
                            round(sold_scr.get(pid, 0.0)), round(bought_scr.get(pid, 0.0))])
        players.sort(key=lambda r: (r[1] + r[2], r[6]), reverse=True)
        out["windows"][str(w)] = {
            "days": covered, "payouts": payouts, "dismantled": dis, "crafted": craft,
            "scraps": {"from_dismantles": round(sum(s for _, s in tot["dis"].values())),
                       "into_crafts": round(sum(s for _, s in tot["craft"].values())),
                       "sold_on_market": round(sum(sold_scr.values())), "bought_on_market": round(sum(bought_scr.values()))},
            "player_columns": ["id", "case1", "case2", "drops_value", "cases_cost", "cases_result",
                               "dismantled", "scraps_from_dismantles", "crafted", "scraps_into_crafts", "steel_into_crafts",
                               "crafted_value", "craft_materials", "craft_result", "scraps_sold", "scraps_bought"],
            "players": players}
    return out


def write_cases(call, public_dir, archive_dir, payload, now, gear=None):
    state, read = collect(call, archive_dir, now)
    if gear is None:
        try:
            gear = json.loads((Path(public_dir) / "gear.json").read_text(encoding="utf-8")).get("items") or {}
        except (OSError, ValueError):
            gear = {}
    body = build(archive_dir, payload, gear, now)
    body["read_this_run"] = read
    Path(public_dir).mkdir(parents=True, exist_ok=True)
    (Path(public_dir) / "cases.json").write_text(json.dumps(body, separators=(",", ":")), encoding="utf-8")
    return 1
