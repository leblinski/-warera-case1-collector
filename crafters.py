"""What each player's steel and scrap returned: the last 7 days of crafting, per player.

The recipe is the Calculator's: a tier-t craft uses 6*3^(t-1) scrap and 2^(t-1) steel for a
random piece of that tier (30% weapon, 14% each armour slot); aiming at one slot costs the
same scrap and twice the steel. A player who bought steel and kept it, and sold gear, is
counted as a crafter. Each piece they sold is costed as crafted: a tier where one slot is
most of their sales (60%+, from 20 pieces) as aimed at it, otherwise as random. Steel and
scrap are priced at what they paid over the week; if they bought less than half the scrap
their gear needed, the rest is their own (from worn or dismantled gear) and is valued at the
week's market price.

What it cannot see: gear they crafted and still hold or have listed, and gear they bought or
won in cases rather than crafted. The first shows as steel not yet in sold gear; the second
makes their result look worse than it was.
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

WINDOW = timedelta(days=7)
# Crafting tiers 1-3 costs a third to a half more than the piece sells for (measured over 83
# days), so nobody crafts them: that gear comes from cases. Only tier 4 and up counts as crafted.
MIN_TIER = 4
AIM_SHARE, AIM_MIN = 0.6, 20


def scrap_n(t):
    return 6 * 3 ** (t - 1)


def steel_n(t):
    return 2 ** (t - 1)


def _personal(tag):
    return tag is None or tag == "?"


def _ts(v):
    return datetime.fromisoformat(v.replace("Z", "+00:00"))


def build(payload, now):
    since = now - WINDOW
    mats = defaultdict(lambda: {"steel": [0.0, 0.0], "scraps": [0.0, 0.0], "steel_sold": 0.0, "scraps_sold": 0.0})
    market = {"steel": [0.0, 0.0], "scraps": [0.0, 0.0]}
    for good in ("steel", "scraps"):
        for t in (payload.get("commodities", {}).get(good, {}).get("trades") or []):
            if _ts(t["sold_at"]) < since:
                continue
            q, p = float(t["quantity"]), float(t["unit_price"])
            market[good][0] += q; market[good][1] += q * p
            b, s = t.get("buyer_id"), t.get("seller_id")
            if b and b != s and _personal(t.get("buyer_for", "?")):
                m = mats[b][good]; m[0] += q; m[1] += q * p
            if s and b != s and _personal(t.get("seller_for", "?")):
                mats[s][good + "_sold"] += q
    mkt = {g: (v[1] / v[0] if v[0] else None) for g, v in market.items()}
    gear = defaultdict(list)
    for code, cat in payload.get("categories", {}).items():
        tier, slot = cat.get("tier"), cat.get("slot")
        if not tier or not slot or int(tier) < MIN_TIER:
            continue
        for t in cat.get("transactions") or []:
            if not t.get("seller_id") or not t.get("quantity") or _ts(t["sold_at"]) < since:
                continue
            gear[t["seller_id"]].append((int(tier), slot, float(t["money"]) / float(t["quantity"])))
    rows = []
    for pid, pieces in gear.items():
        m = mats.get(pid)
        if not m or m["steel"][0] - m["steel_sold"] < 1:
            continue
        sq, sg = m["steel"]; cq, cg = m["scraps"]
        ps = sg / sq if sq else mkt["steel"]
        by_tier = defaultdict(Counter)
        for t, slot, _ in pieces:
            by_tier[t][slot] += 1
        aimed = {}
        for t, c in by_tier.items():
            n = sum(c.values()); slot, k = c.most_common(1)[0]
            if n >= AIM_MIN and k / n >= AIM_SHARE:
                aimed[t] = slot
        need_scrap = sum(scrap_n(t) for t, _, _ in pieces)
        own_scrap = cq < need_scrap * 0.5
        pc = cg / cq if cq and not own_scrap else mkt["scraps"]
        if ps is None or pc is None:
            continue
        steel_used, cost, rev = 0.0, 0.0, 0.0
        for t, slot, price in pieces:
            st = steel_n(t) * (2 if aimed.get(t) == slot else 1)
            steel_used += st; cost += scrap_n(t) * pc + st * ps; rev += price
        # per tier: [tier, pieces, slot aimed at or null]
        tiers = [[t, sum(c.values()), aimed.get(t)] for t, c in sorted(by_tier.items())]
        rows.append([pid, round(sq), round(ps, 4), round(cq), round(pc, 4), 1 if own_scrap else 0, len(pieces), tiers,
                     round(rev), round(cost), round(rev - cost), round(max(0.0, sq - m["steel_sold"] - steel_used))])
    rows.sort(key=lambda r: r[8], reverse=True)
    return {"generated_at": now.isoformat(), "from": since.isoformat(), "window_days": 7,
            "market": {"steel": mkt["steel"] and round(mkt["steel"], 5), "scraps": mkt["scraps"] and round(mkt["scraps"], 5)},
            "rules": {"aim_share": AIM_SHARE, "aim_min": AIM_MIN, "min_tier": MIN_TIER},
            "columns": ["id", "steel_bought", "steel_price", "scrap_bought", "scrap_price", "own_scrap", "pieces", "tiers",
                        "revenue", "materials", "result", "steel_left"],
            "crafters": rows}


def write_crafters(public_dir, payload, now):
    body = build(payload, now)
    Path(public_dir).mkdir(parents=True, exist_ok=True)
    (Path(public_dir) / "crafters.json").write_text(json.dumps(body, separators=(",", ":")), encoding="utf-8")
    return 1
