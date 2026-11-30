#!/usr/bin/env python3
"""Does a commodity trade say whom it was for - the player, their country, an MU or a party?

Orders do: a resting order carries `country`, `mu` or `party` beside `user` when an official
placed it for that body. The collector keeps only buyerId and sellerId from a trade, so the
Positions page cannot tell a country minister's own trades from the ones made for the
treasury. Before keeping more, this finds out what a raw trade actually carries.

Pages recent trades of a few goods where country and MU orders rest, counts each distinct
set of field names, and for every field beyond the usual ones prints its name, how often it
appears, and two sample values. Read-only, manual, about twenty requests, prints no key.
"""
import json, os, sys
from collections import Counter, defaultdict
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from collector import OFFICIAL, Client, CollectionError, ApiError, page_data, COMMODITY_TRADE_TYPE

GOODS = ("limestone", "oil", "paper", "iron", "concrete", "steel")
PAGES = 3
USUAL = {"_id", "__v", "money", "itemCode", "quantity", "createdAt", "updatedAt",
         "offerCreatedAt", "transactionType", "buyerId", "sellerId"}


def main():
    key = os.environ.get("WARERA_API_KEY", "").strip()
    if not key:
        print("WARERA_API_KEY is not set", file=sys.stderr)
        return 2
    # The official base: the Gateway has answered 500 to this procedure since 2026-10-16.
    client = Client(OFFICIAL, key, max_seconds=200)
    keysets, extra, samples, types, total = Counter(), Counter(), defaultdict(list), Counter(), 0
    for good in GOODS:
        cursor = None
        for _ in range(PAGES):
            # The same shape the collector sends every run.
            params = {"limit": 100, "itemCode": good, "transactionType": COMMODITY_TRADE_TYPE}
            if cursor:
                params["cursor"] = cursor
            try:
                rows, cursor = page_data(client.call("transaction.getPaginatedTransactions", params))
            except (CollectionError, ApiError) as exc:
                print(f"  {good}: REJECTED: {str(exc)[:110]}")
                break
            for r in rows:
                if r.get("transactionType") != "trading":
                    continue
                total += 1
                types[r.get("transactionType")] += 1
                keysets[tuple(sorted(r))] += 1
                for k in r:
                    if k in USUAL:
                        continue
                    extra[k] += 1
                    if len(samples[k]) < 2:
                        v = r[k]
                        samples[k].append(json.dumps(v, separators=(",", ":"))[:120])
            if not cursor:
                break
    if not total:
        print("No trades read - nothing below means anything.")
    print(f"{total} trades read across {', '.join(GOODS)}; transactionType {dict(types)}\n")
    print("Distinct field sets:")
    for ks, n in keysets.most_common():
        print(f"  {n:5d}  {', '.join(k for k in ks if k not in ('_id', '__v'))}")
    print("\nFields beyond the usual ones:")
    if not extra:
        print("  none - a trade does not say whom it was for")
    for k, n in extra.most_common():
        print(f"  {k}: in {n} of {total} trades; e.g. {' | '.join(samples[k])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
