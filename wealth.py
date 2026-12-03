"""Gold and wealth of the players at the top of the leaderboards.

The game's player lookup (user.getUserById) carries each player's wealth broken down: gold
in hand ('money'), companies, goods, equipment, weapons and the total. It is one request per
player, so only the players a leaderboard puts in its top 50 are kept: the leaderboards that
show wealth are trading and trading + crafting, over 7 days and over 30. Every one of them is
read again each run, so a figure is never more than a run old; the page hides any more than
an hour old, asks the game live for anyone further down, and refreshes every row of a
leaderboard picture before it is drawn. State in data/archive/wealth.json (committed); the
page reads public/wealth.json. Nothing here can fail a run.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

TOP = 50
PER_RUN = 220             # four boards of 50 overlap heavily; this is a ceiling, not a target
STALE = timedelta(minutes=10)   # a second run inside ten minutes does not ask again
FIELDS = ("money", "companies", "items", "equipments", "weapons", "total")


def _top(totals, n=TOP):
    return [pid for pid, v in sorted(totals.items(), key=lambda kv: kv[1], reverse=True)[:n] if pid]


def boards(now, trade_daily, craft_daily, n=TOP):
    """Each board's top n, from profit by player and day: trading 7 and 30 days, trading +
    crafting 7 and 30 days."""
    out = []
    for days in (7, 30):
        first = (now - timedelta(days=days - 1)).date().isoformat()
        trade, both = {}, {}
        for src, into in ((trade_daily, (trade, both)), (craft_daily, (both,))):
            for pid, per_day in (src or {}).items():
                v = sum(x for day, x in per_day.items() if day >= first)
                for d in into:
                    d[pid] = d.get(pid, 0.0) + v
        out += [_top(trade, n), _top(both, n)]
    return out


def watch_list(public_dir, now=None, trade_daily=None, craft_daily=None):
    if trade_daily and now is not None:
        lists = boards(now, trade_daily, craft_daily)
    else:  # no day-by-day profit to rank on: the published 30-day tables
        pub, lists = Path(public_dir), []
        try:
            lists.append([r["id"] for r in json.loads((pub / "traders.json").read_text(encoding="utf-8"))["top"][:TOP]])
        except (OSError, ValueError, KeyError):
            pass
        try:
            c = json.loads((pub / "crafters30.json").read_text(encoding="utf-8"))
            lists.append([r[0] for r in sorted(c["crafters"], key=lambda r: r[10], reverse=True)[:TOP]])
        except (OSError, ValueError, KeyError, IndexError):
            pass
    seen, out = set(), []
    for ids in lists:
        for i in ids:
            if i and i not in seen:
                seen.add(i); out.append(i)
    return out


def read_wealth(data):
    w = ((data or {}).get("stats") or {}).get("wealth") or {}
    if not isinstance(w, dict) or "money" not in w:
        return None
    return {k: round(float(w[k]), 2) for k in FIELDS if isinstance(w.get(k), (int, float))}


def write_wealth(call, public_dir, archive_dir, now, per_run=PER_RUN, trade_daily=None, craft_daily=None):
    """`call(procedure, params)` asks the game; a refusal for one player skips that player."""
    state_path = Path(archive_dir) / "wealth.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {"players": {}}
    players = state.setdefault("players", {})
    wanted = watch_list(public_dir, now, trade_daily, craft_daily)
    keep = set(wanted)
    for pid in list(players):
        if pid not in keep:
            del players[pid]
    due = [p for p in wanted if p not in players or now - datetime.fromisoformat(players[p]["at"]) >= STALE]
    due.sort(key=lambda p: players.get(p, {}).get("at", ""))
    fetched = 0
    for pid in due[:per_run]:
        try:
            w = read_wealth(call("user.getUserById", {"userId": pid}))
        except Exception:
            continue
        if w:
            players[pid] = w | {"at": now.isoformat()}
            fetched += 1
    state["checked_at"] = now.isoformat()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    feed = {"generated_at": now.isoformat(), "fields": list(FIELDS), "players": players, "fetched_this_run": fetched,
            "watching": len(wanted)}
    Path(public_dir).mkdir(parents=True, exist_ok=True)
    (Path(public_dir) / "wealth.json").write_text(json.dumps(feed, separators=(",", ":")), encoding="utf-8")
    return 1
