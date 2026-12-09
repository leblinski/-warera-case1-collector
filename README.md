# WarEra Case I collector

Standalone, read-only collector for the 36 Case I equipment categories. Every 10 minutes it
commits a write-once daily archive, carries a rolling cache forward in the Actions cache, and
publishes per-item price files to the VaultEra suite's private feed store, which signed-in
players read through the suite. Nothing is served publicly.

## Setup

1. Add a valid WarEra API key as the repository Actions secret `WARERA_API_KEY`:
   [repository secrets](https://github.com/leblinski/-warera-case1-collector/settings/secrets/actions).
   Use an API key issued through your WarEra account, never a session cookie or password.
   Do not commit the key or paste it into source files.

   Optionally add a `DISCORD_WEBHOOK` secret to have each run say how it went in a channel.
   A webhook URL is a bearer credential - anyone holding it can post - so it belongs in the
   repository's secrets and nowhere else, least of all in a published file. Set the
   repository variable `DISCORD_ONLY_WHEN_WRONG` to `true` to hear only about runs that
   failed or finished degraded.

   To publish the feed, add `CLOUDFLARE_API_TOKEN` (a Cloudflare API token with
   Workers Scripts: Edit) and `CLOUDFLARE_ACCOUNT_ID` as secrets too. Each run deploys
   `public/` to the Worker in `feed/`, which has no public address: the suite reaches it
   over a service binding after a sign-in. Without the two secrets the run still collects
   and commits, and the feed is simply not updated.

   To keep the history files in Cloudflare R2 rather than in git (`store.py`): create a
   private R2 bucket named `warera-archive`, then an R2 API token with Object Read & Write
   on that bucket only, and add its key pair as the secrets `R2_ACCESS_KEY_ID` and
   `R2_SECRET_ACCESS_KEY`. Run **Seed the R2 archive** once under Actions: it copies every
   file in, reads each back, and stores the whole git history as one bundle under
   `backup/`. From then on each run brings the files down, saves what changed and keeps
   every changed file's previous copy for 30 days (`python store.py restore --at <UTC time>
   --to <dir>` rebuilds any moment in that window).
2. Push the project to `main`. Changes to the collector, config, tests, or workflow
   automatically start collection. You can also select **Run workflow** under
   [Actions](https://github.com/leblinski/-warera-case1-collector/actions).
3. A successful run commits the daily archive and book snapshots to `main`. The workflow's
   job requests `contents: write`; repository rules must permit its bot to update `main`.

Collection is driven by an external scheduler calling `workflow_dispatch`, not by
`schedule`. Three cron expressions - `*/10`, the same cadence offset off the round minutes,
and `7,22,37,52` - produced no scheduled run at all across about eight hours. The fourth
did fire, but delivered 2 runs in the following 8 hours against roughly 32 requested, in
gaps of about 2h40m each: a 6% delivery rate and an effective cadence of nearly three
hours. Meanwhile every push-triggered run started in the same second it was created.

So `schedule` here is not dead, it is simply unrelated to the interval requested, and
asking more often does not make it deliver more. Runner supply was never the constraint.
`workflow_dispatch` is a different path that the caller triggers directly, so it does not
depend on that dispatcher at all.

`41 * * * *` remains as an hourly fallback, worth about what it costs: at roughly one
delivery every few hours it will not hold the cadence on its own, but it keeps collection
alive rather than stopped if the external scheduler fails or its token expires. The workflow otherwise uses a manual trigger, one serialized
collection job, Python 3.12, and no third-party Python dependencies. GitHub scheduled runs can still be delayed by tens of minutes or
skipped entirely; this is a requested cadence, not a guaranteed delivery time, and the
collector is built to tolerate that - a late run simply collects a longer span, and the
six-hourly full rescan recovers anything an overlap missed. GitHub may disable
public-repository schedules after 60 days without repository activity. Actions minutes
are free and unmetered on public repositories, so the cadence is bounded by courtesy to
the upstream Gateway, not by a minutes quota. (That is also why this repository stays public:
as a private one it would need about ten times the free minutes.)

### Driving collection from an external scheduler

Any service that can send an authenticated POST on a timer will do; the steps below use
[cron-job.org](https://cron-job.org), which is free.

Create a [fine-grained personal access token](https://github.com/settings/personal-access-tokens/new)
with **Repository access** set to only this repository and one permission, **Actions:
Read and write**. Nothing else is needed, and no other repository should be selected. Then
schedule this request every 15 minutes:

```
POST https://api.github.com/repos/leblinski/-warera-case1-collector/actions/workflows/collect.yml/dispatches

Accept: application/vnd.github+json
Authorization: Bearer <token>
X-GitHub-Api-Version: 2022-11-28
Content-Type: application/json

{"ref": "main"}
```

A successful dispatch returns **204 No Content** with an empty body. A 401 means the token
is wrong or expired, a 403 means it lacks Actions write on this repository, and a 404
usually means the token cannot see the repository at all rather than that the workflow is
missing.

Fine-grained tokens default to a 90 day expiry, and an expiring token stops collection
silently on a date nobody remembers. The token driving this one was deliberately created
without an expiry to remove that failure, which trades a scheduled outage for a credential
that stays valid until it is revoked by hand at
[personal access tokens](https://github.com/settings/personal-access-tokens). It is worth
what it costs here: the token carries one permission, Actions write, on one public
repository, so the most it can do is start collection runs. It cannot read
`WARERA_API_KEY`, which is not readable through the API at all, and it cannot alter the
workflow to expose it, which would need contents write.

Collection can still stop without any error appearing: the token revoked, the scheduler's
job paused, or cron-job.org disabling it after repeated failures. So the freshness of the
published `generated_at` is the thing to watch, not the Actions page - a consumer showing
data hours old means dispatches have stopped, whatever the reason. The calculator surfaces
it as "Prices collected N min ago", and its "gap between sources" line is the second
signal: it reappears when the collector falls far enough behind that its history no longer
meets the live sales a browser fetches.

**Run workflow** under Actions remains available at any time and needs no token.

## Local usage

Python 3.11 or newer is required. Set `WARERA_API_KEY` in your environment without
saving it in the repository, then run:

```sh
python -m unittest discover -s tests -v
python collector.py
python collector.py --validate --require-healthy
```

`--public-dir` (default `public/`), `--archive-dir` (default `data/archive/`) and
`--books-dir` (default `data/books/`) control where the published files, the daily sale
archive and the order-book history are written.

The source is the official API, `https://api2.warera.io/trpc`, which needs an API key
for the transaction data. `--output PATH`, `--max-pages N`, and `--max-seconds N`
are available. Use a separate output path for experiments. Missing keys and corrupt
existing caches cause a nonzero exit without overwriting the cache.

## Collected data

`config/case1_items.json` lists six tiers with one weapon plus boots, helmet,
gloves, chest and pants in each tier:

| Tier | API rarity | Weapon | Armour suffix |
| --- | --- | --- | --- |
| Basic | common | knife | 1 |
| Reinforced | uncommon | gun | 2 |
| Advanced | rare | rifle | 3 |
| Elite | epic | sniper | 4 |
| Legendary | legendary | tank | 5 |
| Mythic | mythic | jet | 6 |

One shared market scan uses `transactionType=itemMarket`, `limit=100`, and the
returned `nextCursor`. It distributes records by exact `itemCode` into all 36
categories, ignoring equipment outside Case I. This avoids 36 separate filtered
history queries. Category `pages_fetched` counts shared pages, not extra requests
per category. Prices and order books are collected before the market scan so a
slow history request cannot starve commodity collection.

Retention is 168 hours (one week) and accumulates forward: the source only exposes a short
rolling window, so a fresh cache reaches full depth only after running for a week.
`coverage_start` on each price file reports the depth actually reached.

Incremental runs revisit 30 minutes before the previous successful checkpoint to capture
delayed ingestion. The upstream Gateway scrapes every 5 seconds, so this is several hundred
times the expected delay; a backstop scan every six hours recovers anything the overlap
missed, reading 3 hours deep rather than stopping at the first record it already has.

That backstop is deliberately bounded. Re-reading the whole retention window costs roughly
62 pages per hour of history, so a week is several thousand pages and cannot complete in one
run - and a scan that runs out of time never advances `last_full_scan_at`, which makes the
next run attempt the same impossible scan again. The retained week is built by accumulating
forward, not by re-paging, so only a cache that has never reached the boundary pages all the
way to it.

Each cached sale stores only the fields that come straight from the API: stable transaction
ID, sale timestamp, seller/buyer IDs, offer timestamp, money, quantity, exact `skills` and
`stats`, and equipment `state`/`max_state`. Everything else the collector publishes -
unit price, condition ratio, full-condition flag, roll key, time-to-sell, comparability and
quality flags - is recomputed on read by `derive_transaction`.

Storing primitives instead of their consequences is what makes a derived field unable to
drift from the values it came from, and it cut the rolling file by 76% (53.0 MB to 12.5 MB
on real data), which is what makes a one-week window fit at all. Rolls stay exact; nothing
is rounded or bucketed. Schema 1 caches migrate in place without a refetch.

Only single equipment sales with known 100% condition, valid exact stats, and a
positive price enter comparisons. Used equipment remains in the raw cache. Missing
stats/condition are flagged and excluded; they are never assumed to be full condition.
Fields the collector does not publish are no longer retained, so unknown or future API fields
are not available for auditing from the cache alone. Git history holds the schema 1 snapshots
that did carry them.

Note that retention (168 hours) and the comparison windows below (24 and 48 hours) are
separate. Stale sales make poor comparables, so the published statistics stay narrow, while
the retained rows in each price file let a consumer recompute over the full week.

Per exact roll, `primary_24h` and `fallback_48h` contain sample count, median,
12-hour half-life recency-weighted mean, weighted median, min/max, and median
time-to-sell. Three or more recent sales select the 24-hour window; fewer select
the full 48-hour window and flag low sample size when still below three. These
statistics describe completed sales, not guaranteed executable prices, net proceeds,
or a full case-profit/EV model. There is no interpolation between rolls.

Commodity coverage is `case1` (Case I), `scraps` (Scrap), and `steel` (Steel).
It includes current reference prices, up to 100 orders on each side when returned
by the source, best bid/ask, timestamps, and raw order-book responses. Empty sides
have null best prices. The live API's `buyOrders` and `sellOrders` structure is
handled explicitly.

## Output health and failure safety

- `generated_at` is the run's observation cutoff; `updated_at` advances only when
  every category and commodity succeeds with no recorded data-quality issues.
- `status` is `ok` or `degraded`. `health` lists failed categories/commodities and
  sample counts. Each category/commodity also carries its own status and timestamps.
- Individual failures retain valid cached data, prune observations older than 48
  hours, and never advance the failed category's successful checkpoint. A failed
  initial backfill cannot cause an incremental run to skip missing pages.
- Repeated cursors, page/time caps, malformed response schemas, authentication
  errors and wrong-category records produce explicit failures, not empty success.
- One shared limiter caps requests at approximately 120/minute, below the Gateway's
  documented 200/minute limit. Retries honor HTTP `Retry-After`; 401/403 are not retried.
- Writes use a temporary file followed by atomic replacement. Before replacement,
  validation recomputes roll statistics and checks IDs, age limits, raw/normalized
  consistency, and all 36 category keys.
- The workflow commits valid partial results and then fails visibly if collection
  was degraded. An invalid cache is never saved or committed. An artifact is retained
  for two days when a JSON file exists. Code tests never use a real API key.

## Published files

Consumers read these through the suite (`/data/...`, signed in); only the archive and the book
history are committed.

| Path | Size | Contents |
| --- | --- | --- |
| `index.json` | ~1 KB gz | Freshness, per-item status, commodity prices and best bid/ask |
| `summary.json` | ~68 KB gz | Every item's roll statistics, no sale rows |
| `commodities.json` | ~23 KB gz | Full scrap/steel/Case I order books, fetched on demand |
| `prices/<item>.json` | 8-61 KB gz | One item: roll list, statistics, and compact sale rows |
| `data/archive/<date>.json` | ~860 KB gz | One completed UTC day of sales, written once |
| `data/books/<date>.jsonl` | ~30 KB gz | One UTC day of order-book snapshots, one line a run |

Prices are an outcome; a book is intent, and a snapshot not taken is gone for good. Each run
appends one line holding the full aggregated depth of all three commodity books - both sides,
every price level, `[price, quantity]` best first. Aggregating 200 raw orders into about 70
price rungs makes a snapshot 1.6 KB and a day of them 0.15 MB, so nothing is trimmed and
nothing expires: the whole history costs about 55 MB a year against a repository already
growing 5.5 MB a day. Re-running for a timestamp already recorded replaces that line rather
than sampling twice.

A client fetches `index.json` and `summary.json` on load - that is every price for every item
in about 69 KB - and pulls an item's sale rows only when it needs the underlying history.
Sale rows are `[unit_price, sold_at_epoch_seconds, time_to_sell_seconds, roll_index]` against
the file's own `rolls` array.

The archive is committed; the rolling cache and the served files are not, so neither costs
repository growth. Archive files cover only completed days - today is still accumulating - so
once written a day file does not change again, and contributes no further delta. Expect roughly
315 MB of archive per year at current volume.

The rolling cache is state between runs rather than source, and committing it was a mistake
that took two weeks to become fatal. It is a single JSON that changes throughout, so every
commit stored a whole fresh blob: 87 MB by the time it broke, pushed every fifteen minutes,
half a gigabyte of repository in a fortnight, until GitHub rejected the push with
`fatal error in commit_refs` and collection stopped advancing. It now rides the Actions cache,
written under a fresh key each run and restored by key prefix, so the newest wins without ever
overwriting an entry. A cache miss is survivable rather than free: the run rebuilds from an
empty cache, which is what the very first run did, and costs one degraded cycle.

The 168-hour limit applies to the current JSON's transactions and commodity
observations. The daily archive retains everything older, equipment sales as
`data/archive/<day>.json` and commodity fills as `data/archive/trades/<day>.json.gz`;
this is not a historical data deletion policy.

Commodity fills are archived columnar and gzipped, with the accounts and item codes lifted
into their own tables and the timestamp reduced to a second of the day. A day is about
fifty thousand fills: eleven megabytes written plainly, two like this, one once gzipped.
Whose money moved through a market is a question asked about last month, so it cannot
depend on a reader having had a browser open at the right moment. The collector cannot guarantee the upstream Gateway's
database is complete; `history_complete` means pagination reached the requested
boundary or the source reported its end of history. Sparse categories may have
zero trades even when fetched successfully.

## Measuring how far back one request reaches

The browser calculator reads recent equipment sales with a single filtered request and
merges them over this collector's published history. That only holds while the newest row
the collector has and the oldest row the request returns overlap. On a busy item they may
not: a request returns a fixed number of rows, and a fixed number of rows covers less time
the faster the item trades. A window neither source saw reads as thin trading rather than
as missing data, which is the failure worth catching.

`tools/probe_gateway.py` answers the two questions that decide it against the live Gateway
rather than by arithmetic - what page size the Gateway actually honours, and how many hours
a page of that size reaches back for the busiest categories. Run it from
**Actions -> Probe gateway page depth -> Run workflow**; it is manual only, read-only, and
never runs on a schedule. Locally:

```sh
python tools/probe_gateway.py --codes sniper,boots4,jet --limits 100,200,500
```

Its closing line reports the shallowest reach across the items probed. The collector has to
publish more often than that figure for the two sources to meet.

## Validation and provenance

This version was reconstructed from the requirements in the referenced conversation.
The original `warera-case1-collector.zip` was not available through the conversation
handoff, so an identical original directory structure could not be verified.

On 2026-08-31, the live official game config confirmed all 36 codes and rarities.
Public commodity price/order-book calls succeeded. The first authenticated Actions
run retrieved live equipment sales but exposed slow category-filtered queries and
a timestamp-precision mismatch in summary validation. The collector now scans the
shared market stream and uses the serialized timestamp precision throughout.
The [first successful live run](https://github.com/leblinski/-warera-case1-collector/actions/runs/33374184973)
collected 43,535 sales across all 36 categories, plus all three commodity prices
and order books, with zero data-quality issues. Its JSON was committed to `main`.
The [next successful run](https://github.com/leblinski/-warera-case1-collector/actions/runs/33374990632)
validated the rolling update: 43,616 retained sales, 208 new IDs, and 127 expired
IDs removed, using 18 API requests. Both runs completed on 2026-08-31.
All 28 local tests pass. Validation permits a relative/absolute tolerance of
1e-12 for derived floating summaries because Windows and Linux can differ by one
last decimal place. Original transactions, equipment, exact roll values, counts,
and timestamps remain checked without that floating-summary tolerance.
Check the latest Actions run and JSON health fields for ongoing collection status.

Sources checked for protocol/schema compatibility:

- [Python client transaction model](https://github.com/WarEraProjects/api-client-py/blob/main/warera/models/transaction.py)
- [Python client equipment model](https://github.com/WarEraProjects/api-client-py/blob/main/warera/models/inventory.py)
- [GitHub schedule behavior](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)
