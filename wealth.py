"""Gold and wealth of the players worth watching.

The game's player lookup (user.getUserById) carries each player's wealth broken down: gold
in hand ('money'), companies, goods, equipment, weapons and the total. It is one request per
player, so this does not try to cover everyone: the top 300 traders and top 200 crafters over
30 days (from the files this run just published) are kept, and each run refreshes the few
dozen whose figures are oldest, so nobody on the list is much more than 6 hours out of date.
The page can ask the game live for any one player on demand.

State in data/archive/wealth.json (committed); the page reads public/wealth.json.
Nothing here can fail a run.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

PER_RUN = 60
STALE = timedelta(hours=6)
TOP_TRADERS, TOP_CRAFTERS = 300, 200
FIELDS = ("money", "companies", "items", "equipments", "weapons", "total")


def watch_list(public_dir):
    pub, ids = Path(public_dir), []
    try:
        ids += [r["id"] for r in json.loads((pub / "traders.json").read_text(encoding="utf-8"))["top"][:TOP_TRADERS]]
    except (OSError, ValueError, KeyError):
        pass
    try:
        c = json.loads((pub / "crafters30.json").read_text(encoding="utf-8"))
        ids += [r[0] for r in sorted(c["crafters"], key=lambda r: r[10], reverse=True)[:TOP_CRAFTERS]]
    except (OSError, ValueError, KeyError, IndexError):
        pass
    seen, out = set(), []
    for i in ids:
        if i and i not in seen:
            seen.add(i); out.append(i)
    return out


def read_wealth(data):
    w = ((data or {}).get("stats") or {}).get("wealth") or {}
    if not isinstance(w, dict) or "money" not in w:
        return None
    return {k: round(float(w[k]), 2) for k in FIELDS if isinstance(w.get(k), (int, float))}


def write_wealth(call, public_dir, archive_dir, now, per_run=PER_RUN):
    """`call(procedure, params)` asks the game; a refusal for one player skips that player."""
    state_path = Path(archive_dir) / "wealth.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {"players": {}}
    players = state.setdefault("players", {})
    wanted = watch_list(public_dir)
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
