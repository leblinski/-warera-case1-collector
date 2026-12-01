"""Watch WarEra's own news for updates, and say which goods each one touches.

Game updates move prices slowly - ammo rose 45% over the three weeks after the damage
leagues (v0.28.2), iron 14% in the week after the job market went (v0.27) - and the dev
notes for v0.27 were public five days before it went live. Knowing early is the edge, so
once an hour the collector reads the article list on warera.io, reads each new update post
once (a version release, dev notes, a test-server preview), notes the game version shown on
the site, and records which goods the post mentions with the sentence it mentions them in.

State lives in data/archive/updates.json (committed); the page reads public/updates.json.
Nothing here can fail a run: if the site is down or changes shape, the last list stands.
"""
from __future__ import annotations

import html
import json
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.request import Request, urlopen

SITE = "https://warera.io"
LIST_URL = SITE + "/en/articles?category=news"
CHECK_EVERY = timedelta(minutes=55)
NEW_PER_RUN = 8
UA = "warera-case1-collector/1.0 (update watcher; reads the public news page hourly)"

# Which articles count as updates: official posts, and dev notes / previews by anyone.
UPDATE_SLUG = re.compile(r"^v\d+-\d+|patch|dev-?notes|test-server|maintenance|future-new-update|summary-update", re.I)

# Goods by the words a patch note uses for them. Lead is matched capitalised only, because
# "lead" is far more often a verb than an ore in a patch note.
GOODS = {
    "steel": r"\bsteel\b", "iron": r"\biron\b", "scraps": r"\bscraps?\b",
    "oil": r"\boil\b", "petroleum": r"\bpetroleum\b",
    "lightAmmo": r"\blight ammo\b", "heavyAmmo": r"\bheavy ammo\b",
    "ammo": r"(?<!light )(?<!heavy )\bammo(?:nition)?\b",
    "bread": r"\bbread\b", "steak": r"\bsteaks?\b", "cookedFish": r"\bcooked fish\b",
    "fish": r"(?<!cooked )\bfish\b", "grain": r"\bgrain\b", "livestock": r"\b(?:livestock|cattle|cows?)\b",
    "concrete": r"\bconcrete\b", "limestone": r"\blimestone\b",
    "paper": r"\bpaper\b", "wood": r"\bwood\b(?!en)", "woodenCase": r"\bwooden cases?\b",
    "coca": r"\bcoca\b", "cocain": r"\bcocaine?\b", "lead": r"(?-i:\bLead\b)",
    "case1": r"(?<!wooden )(?<!elite )\b(?:case i\b|cases?\b(?! ii))", "case2": r"\b(?:elite cases?|case ii)\b",
}
GOOD_RE = {code: re.compile(p, re.I) for code, p in GOODS.items()}


def fetch(url, timeout=20):
    with urlopen(Request(url, headers={"User-Agent": UA, "Accept": "text/html"}), timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def page_text(raw):
    t = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw, flags=re.S | re.I)
    t = html.unescape(re.sub(r"<[^>]+>", " ", t))
    return re.sub(r"\s+", " ", t).strip()


def site_version(raw):
    m = re.search(r"War Era\s+(\d+\.\d+(?:\.\d+)?(?:-[\w.]+)?)", page_text(raw))
    return m.group(1) if m else None


def article_links(raw):
    seen, out = set(), []
    for slug in re.findall(r'href="/en/articles/([a-z0-9-]+)"', raw):
        if slug not in seen:
            seen.add(slug)
            out.append(slug)
    return out


def read_article(slug, raw):
    """Title, date, author's category and the goods it mentions, from one article page."""
    title = re.search(r"<title>([^<]+)</title>", raw)
    title = html.unescape(title.group(1)).split(" | ")[0].strip() if title else slug
    dates = sorted(re.findall(r'"(?:datePublished|createdAt|publishedAt)"\s*:\s*"(\d{4}-\d\d-\d\dT[^"]+)"', raw))
    text = page_text(raw)
    m = re.search(r"(January|February|March|April|May|June|July|August|September|October|November|December) "
                  r"\d{1,2}, \d{4} (official|news|other|guide|\w+) ", text)
    category = m.group(2) if m else None
    body = text[m.end():] if m else text
    body = body.split("Open the app")[0]
    sentences = re.split(r"(?<=[.!?:])\s+", body)
    goods = {}
    for code, rx in GOOD_RE.items():
        for s in sentences:
            if rx.search(s):
                goods[code] = s[:240]
                break
    kind = ("release" if category == "official" and re.match(r"^v\d", slug)
            else "preview" if re.search(r"dev-?notes|patchnotes|test-server|future", slug) else "news")
    version = re.match(r"^v(\d+)-(\d+)(?:-(\d+))?", slug)
    return {"slug": slug, "url": f"{SITE}/en/articles/{slug}", "title": title,
            "published_at": dates[0] if dates else None, "category": category, "kind": kind,
            "version": ".".join(g for g in version.groups() if g) if version else None,
            "goods": goods, "summary": body[:400]}


def write_updates(public_dir, archive_dir, now, fetcher=fetch, pause=1.0):
    state_path = Path(archive_dir) / "updates.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {"articles": {}, "versions": {}}
    checked = state.get("checked_at")
    stale = not checked or now - datetime.fromisoformat(checked) >= CHECK_EVERY
    written = 0
    if stale:
        try:
            raw = fetcher(LIST_URL)
            v = site_version(raw)
            if v:
                state["version"] = v
                state["versions"].setdefault(v, now.isoformat())
            new = [s for s in article_links(raw) if UPDATE_SLUG.search(s) and s not in state["articles"]]
            for slug in new[:NEW_PER_RUN]:
                time.sleep(pause)
                try:
                    art = read_article(slug, fetcher(f"{SITE}/en/articles/{slug}"))
                except Exception:  # one bad page must not stop the rest
                    continue
                art["seen_at"] = now.isoformat()
                state["articles"][slug] = art
            state["checked_at"] = now.isoformat()
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
            written += 1
        except Exception as exc:  # the site being down is not the collector's failure
            print(f"Update watcher: could not read warera.io ({exc}); keeping the last list.", flush=True)
    arts = sorted(state.get("articles", {}).values(), key=lambda a: a.get("published_at") or "", reverse=True)
    feed = {"generated_at": now.isoformat(), "checked_at": state.get("checked_at"),
            "version": state.get("version"), "versions": state.get("versions", {}),
            "articles": [{k: a.get(k) for k in ("slug", "url", "title", "published_at", "seen_at", "category",
                                                   "kind", "version", "goods", "summary")} for a in arts]}
    Path(public_dir).mkdir(parents=True, exist_ok=True)
    (Path(public_dir) / "updates.json").write_text(json.dumps(feed, separators=(",", ":")), encoding="utf-8")
    return written + 1
