"""Alliances: names, member countries and logos, kept once a day.

The game serves logos from a host that does not let a page draw them into a picture, so a
saved leaderboard image would lose them. A copy here is served from this site, which does.
About a dozen requests a day: the countries list and one lookup per alliance; a logo is
downloaded again only when its address changes.

Country flags the same way: each fetched once (when first seen) into data/archive/flags and
served as public/flags/<code>.svg.

State and logos in data/archive/alliances (committed); public/alliances.json and
public/alliances/<file> are rewritten every run. Nothing here can fail a run.
"""
from __future__ import annotations

import json
import re
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from urllib.request import Request, urlopen

REFRESH = timedelta(hours=24)
MAX_LOGO = 1_000_000


def fetch_bytes(url, timeout=20):
    with urlopen(Request(url, headers={"User-Agent": "warera-case1-collector"}), timeout=timeout) as r:
        data = r.read(MAX_LOGO + 1)
    if len(data) > MAX_LOGO:
        raise ValueError("logo too large")
    return data


def _ext(url):
    m = re.search(r"\.(png|jpe?g|webp|gif|svg)(?:$|\?)", url or "", re.I)
    return "." + m.group(1).lower() if m else ".png"


FLAG_URL = "https://media.warera.io/images/flags/{}.svg"


def mirror_flags(countries, fetch, flags):
    """Each country's flag, fetched once; a failed one is tried again next refresh."""
    flags.mkdir(parents=True, exist_ok=True)
    for c in countries or []:
        code = str(c.get("code") or "").lower()
        if re.fullmatch(r"[a-z]{2,3}", code) and not (flags / f"{code}.svg").exists():
            try:
                (flags / f"{code}.svg").write_bytes(fetch(FLAG_URL.format(code)))
            except Exception:
                pass


def refresh(call, fetch, store, old):
    countries = call("country.getAllCountries", {})
    if isinstance(countries, dict):
        countries = countries.get("items") or []
    try:
        mirror_flags(countries, fetch, store.parent / "flags")
    except OSError:
        pass
    members = {}
    for c in countries or []:
        if c.get("allianceId") and c.get("_id"):
            members.setdefault(c["allianceId"], []).append(c["_id"])
    out = {}
    for aid, cids in members.items():
        prev = old.get(aid) or {}
        try:
            d = call("alliance.getById", {"allianceId": aid}) or {}
        except Exception:
            if prev:
                out[aid] = prev | {"countries": sorted(cids)}
            continue
        entry = {"name": d.get("name") or prev.get("name") or "Alliance", "countries": sorted(cids),
                 "avatar": d.get("avatarUrl"), "file": prev.get("file")}
        if entry["avatar"] and (entry["avatar"] != prev.get("avatar") or not prev.get("file") or not (store / prev["file"]).exists()):
            try:
                name = aid + _ext(entry["avatar"])
                (store / name).write_bytes(fetch(entry["avatar"]))
                entry["file"] = name
            except Exception:
                entry["avatar"] = prev.get("avatar")          # try again next time
        out[aid] = entry
    for f in store.iterdir():                                 # logos of alliances that are gone
        if f.is_file() and f.name != "state.json" and not any(e.get("file") == f.name for e in out.values()):
            f.unlink()
    return out


def write_alliances(call, public_dir, archive_dir, now, fetch=fetch_bytes):
    store = Path(archive_dir) / "alliances"
    store.mkdir(parents=True, exist_ok=True)
    state_path = store / "state.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {"alliances": {}}
    checked = state.get("checked_at")
    if (not checked or now - datetime.fromisoformat(checked) >= REFRESH or not state.get("alliances")
            or not any((Path(archive_dir) / "flags").glob("*.svg"))):
        got = refresh(call, fetch, store, state.get("alliances") or {})
        if got:
            state = {"checked_at": now.isoformat(), "alliances": got}
            state_path.write_text(json.dumps(state, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    pub = Path(public_dir) / "alliances"
    pub.mkdir(parents=True, exist_ok=True)
    flags, pub_flags, n_flags = Path(archive_dir) / "flags", Path(public_dir) / "flags", 0
    if flags.is_dir():
        pub_flags.mkdir(parents=True, exist_ok=True)
        for f in flags.glob("*.svg"):
            shutil.copyfile(f, pub_flags / f.name); n_flags += 1
    feed = {}
    for aid, e in (state.get("alliances") or {}).items():
        logo = None
        if e.get("file") and (store / e["file"]).exists():
            shutil.copyfile(store / e["file"], pub / e["file"])
            logo = "alliances/" + e["file"]
        feed[aid] = {"name": e.get("name"), "countries": e.get("countries") or [], "logo": logo}
    (Path(public_dir) / "alliances.json").write_text(
        json.dumps({"generated_at": now.isoformat(), "checked_at": state.get("checked_at"), "alliances": feed},
                   separators=(",", ":")), encoding="utf-8")
    return 1 + sum(1 for v in feed.values() if v["logo"]) + n_flags
