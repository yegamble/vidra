# PERFORMANCE.md — measured performance record

The working record of the performance programme: baselines, what was changed,
how it was measured, what did not work, and what is still slow. Every number in
this file was produced by the commands beside it. A claim with no number next to
it is labelled as an estimate or an open question.

**On "1000x".** It is the aspiration, not a result. Nothing here is reported as
faster than it measured. Where the honest multiplier is 3x, the file says 3x.
Order-of-magnitude wins exist only where work grows with the catalogue and can
be made to stop growing (an index-ordered page instead of a full sort, an
answer shared instead of recomputed). Everything else is a constant factor.

## Method

- **Where:** a disposable 4-vCPU / 16 GB Linux container. Postgres, Redis, the
  api and the load generator all share those four cores, so absolute
  throughput is lower than a real host would give and the load generator
  competes with the system under test. Ratios between two runs on the same
  box are the result; absolute req/s are not a capacity claim.
- **Never production.** Nothing in `perf/` may be pointed at a real instance.
  `perf/bench.sh` refuses a non-loopback API.
- **Postgres:** 16.16 with the settings the prod overlay sets that affect plans
  (`jit=off`, `shared_buffers=512MB`, `effective_cache_size=3GB`,
  `pg_stat_statements`). **Production ships Postgres 18**; plans were not
  re-verified on 18 (open item below).
- **Corpus** (`perf/seed.sql`, deterministic, ~1.25 GB): 20k users, 5k
  channels, 200k videos (182k public + published, cubic skew toward a few
  large channels), 400k video files, 282k tags, 2.07M comments (hot threads of
  50k / 10k / 5k), 1M ratings, 420k follows, 1.2M history rows. The signed-in
  viewer (`perf/seed-viewer.sql`) follows 200 channels, mutes 30 accounts and
  blocks 20.
- **Load:** `perf/loadgen` — stdlib-only, closed loop, keep-alive, reports
  throughput and p50/p95/p99/max from every sample (no sampling, no
  coordinated-omission correction: under saturation the tail is understated).
- **Warm vs cold are separate rows.** "hit" = same anonymous URL inside core's
  15 s cache window. Signed-in routes have no application cache, so every
  request pays the whole query path with Postgres buffers warm. Cold-buffer
  runs (Postgres restarted, OS page cache dropped) are recorded separately.
- **Equivalence before speed.** A change is kept only if old and new produce
  the same rows in the same order (SQL) or the same bytes (HTTP) across the
  input matrix listed with it, and the owning repo's gate is green.

### Reproduce

```bash
createdb vidra && DATABASE_URL=postgres://vidra:vidra@127.0.0.1:5432/vidra?sslmode=disable
(cd vidra-core && go run ./cmd/api migrate up)
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -q -f perf/seed.sql
# start the api on 127.0.0.1:18080 with RATE_LIMIT_ENABLED=false, TRANSCODING_ENABLED=false,
# MALWARE_SCAN_MODE=disabled, STORAGE_BACKEND=local, JWT_ACCESS_TTL=24h, then:
DATABASE_URL=$DATABASE_URL perf/bench.sh baseline          # c=8, 8 s per route
C=1 D=4s DATABASE_URL=$DATABASE_URL perf/bench.sh solo     # uncontended latency
```

## Baseline (vidra-core `68617c7`, before any change)

Concurrency 8, 8 s per route, warm Postgres buffers.

| Route | req/s | p50 | p95 | p99 | KB/resp |
|---|---:|---:|---:|---:|---:|
| anon feed, recent (cache hit) | 3,908 | 1.71 ms | 4.42 ms | 6.62 ms | 17.7 |
| anon feed, trending (cache hit) | 3,811 | 1.70 ms | 4.55 ms | 6.83 ms | 17.7 |
| anon search, 10 rotating terms | 3.8 | 1.94 s | 2.71 s | 2.80 s | 17.9 |
| anon video detail | 2,610 | 2.82 ms | 5.80 ms | 7.93 ms | 0.9 |
| anon comments, 50k thread | 16.4 | 474 ms | 696 ms | 707 ms | 8.8 |
| anon channel videos (large channel) | 29.6 | 256 ms | 361 ms | 379 ms | 17.8 |
| anon related videos (SQL fallback) | 9.2 | 840 ms | 1.09 s | 1.41 s | 9.5 |
| signed-in feed, recent | 3.4 | 2.19 s | 2.99 s | 3.03 s | 17.7 |
| signed-in feed, trending | 2.2 | 3.53 s | 4.79 s | 5.05 s | 17.7 |
| signed-in search | 3.6 | 2.16 s | 2.90 s | 3.08 s | 17.9 |
| signed-in subscriptions feed | 7.6 | 842 ms | 1.74 s | 1.94 s | 18.0 |
| signed-in subscriptions list | 865 | 8.45 ms | 17.7 ms | 23.5 ms | 6.0 |
| signed-in video detail | 2,069 | 3.35 ms | 8.06 ms | 12.4 ms | 0.9 |
| signed-in watch history | 303 | 25.4 ms | 43.3 ms | 52.5 ms | 19.9 |

The spread is the finding: the same feed is ~1,100x slower for a signed-in
viewer than for an anonymous one, because the anonymous path was already given
dedicated statements and a cache and the signed-in path was not.

Uncontended (concurrency 1) statement times, from `pg_stat_statements`:

| Statement | mean | min | Serves |
|---|---:|---:|---|
| `ListPublicVideosSorted` | 1,011 ms | 343 ms | signed-in / filtered feed |
| `SearchPublicVideos` | 556 ms | 430 ms | local search rows |
| `CountSearchPublicVideos` | 355 ms | 273 ms | search total |
| `ListRelatedVideosFallback` | 217 ms | 191 ms | related videos without vidra-search |
| `ListCommentsByVideo` | 177 ms | 156 ms | comments, 50k thread |
| `ListSubscriptionVideos` | 157 ms | 125 ms | subscriptions feed |
| `ListPublicVideosByChannel` | 97 ms | 78 ms | channel page, large channel |
| `CountPublicVideosSorted` | 84 ms | 66 ms | signed-in feed total |
| `CountCommentsByVideo` | 48 ms | 37 ms | comments total |

CPU profile of the **cached** anonymous feed (8 s, concurrency 8): 31% of api
CPU in `ListNewestThumbnailSHA256s` (one query per request even on a cache
hit), ~30% in JSON encoding of the 18 KB body, the rest allocation and GC.

## Cycles

Status vocabulary: **open — awaiting merge** (PR open, not on `main`),
**merged**, **reverted**. A cycle is not "done" until it is merged.

### C1 — anonymous feed: build the response body once per cache window

- **Repo / PR:** vidra-core,
  [yegamble/vidra-core#41](https://github.com/yegamble/vidra-core/pull/41).
- **Hypothesis (from the profile above):** the rows of the anonymous feed were
  already shared for 15 s, yet every request re-ran the poster-version query and
  re-encoded the same 18 KB document — ~60% of api CPU on the hottest route.
- **Change:** the finished JSON body is kept in the same anonymous cache as the
  rows it was built from (`video.AnonymousCached`), keyed by sort, scope,
  filters, page and the sign-in-wall state. Signed-in callers never read it.
- **Equivalence:** old and new binaries side by side returned byte-identical
  bodies for recent / trending / popular+offset / tag+scope=all / language
  filters; `TestAnonymousFeedBodyIsBuiltOnce` pins: repeat bodies identical, no
  poster-version lookup on a repeat, signed-in caller not served from it,
  different page = different body, a moderator block leaves the cached body on
  the request that made it.
- **Trade-off:** a replaced poster's `thumbnail_version` and a new IPFS-pin
  badge now reach anonymous feed cards when the 15 s window ends instead of on
  the next request — the same lag a view count already had. Takedowns are not
  delayed (same invalidation).
- **Measured** (same box, binaries alternated, c=8; the box was shared with
  other work during this run, which depressed the "before" below its baseline
  figure, so the honest range is given):

  | | req/s | p50 | p99 |
  |---|---:|---:|---:|
  | before (baseline run, quiet box) | 3,908 | 1.71 ms | 6.62 ms |
  | before (same noisy window as "after") | 1,455–2,313 | 2.7–4.1 ms | 12–22 ms |
  | after | 10,961–15,799 | 0.36–0.49 ms | 3.4–5.3 ms |

  **~3–4x against the quiet baseline, ~5–10x within the same window.** A clean
  re-run is owed (see Open questions) before one number is quoted.
- **Status:** merged (`4bdbe06`).

### C2 — recommendations: incremental MMR

- **Repo / PR:** vidra-search,
  [yegamble/vidra-search#120](https://github.com/yegamble/vidra-search/pull/120).
- **Hypothesis:** `ranking.MMR` recomputed every remaining candidate's
  similarity against every selected doc each round — O(n·k²) — and is called
  with k = n.
- **Change:** keep a running maximum per candidate, raised against the newest
  pick only. O(n·k).
- **Equivalence:** `TestMMRMatchesReference` keeps the original as an oracle:
  identical picks in identical order over 5 sizes × 4 seeds × 4 λ × 4 k, with
  exact relevance ties and tag-less docs.
- **Measured** (`go test ./internal/ranking/ -run '^$' -bench BenchmarkMMR
  -benchtime 1s`, noisy box):

  | candidates | before | after | ratio |
  |---:|---:|---:|---:|
  | 50 | 6.85 ms | 0.49 ms | ~14x |
  | 200 | 464 ms | 7.4 ms | ~62x |
  | 350 | 2,100 ms | 20.5 ms | ~102x |

- **Scope caveat:** only `advanced` recommendation mode reaches this; the
  default `simple` mode does not. End-to-end home/related latency in advanced
  mode was not measured here.
- **Status:** merged (`387c088`).

### C3 — channel listings: image flags once per page

- **Repo / PR:** vidra-core,
  [yegamble/vidra-core#42](https://github.com/yegamble/vidra-core/pull/42).
- **Hypothesis:** `channelViewFor` ran `GetChannelImage` twice per channel —
  30 statements for the 15-row FOLLOWING list every signed-in page load asks for.
- **Change:** `ListChannelImageKinds` (`channel_id = ANY($1)`) answers both
  kinds for the page; `/me/subscriptions`, `/me/channels` and
  `/search/channels` use it.
- **Equivalence:** old and new binaries returned byte-identical bodies for
  subscriptions at limit 15 and 100 and channel search at limit 50;
  `TestChannelListingsBatchImageFlags` holds each listing to 0 per-channel + 1
  batched lookup and to the single-channel view's flags.
- **Measured** (binaries alternated, c=8, two rounds):

  | `/me/subscriptions` | req/s before | req/s after | p50 before | p50 after |
  |---|---:|---:|---:|---:|
  | limit=15 | 404–438 | 717–781 | 17.5–19.1 ms | 9.2–10.0 ms |
  | limit=100 | 99–115 | 354–374 | 67–81 ms | 19.7–21.0 ms |

  **~1.8x at the sidebar's page size, ~3.4x at limit=100.** Statements per
  request: 32 → 3 at limit 15.
- **Status:** merged (`f9e5d5f`).

### C4 — signed-in home feed: statements that stop at the page

- **Repo / PR:** vidra-core,
  [yegamble/vidra-core#43](https://github.com/yegamble/vidra-core/pull/43).
- **Hypothesis:** the anonymous feed already had statements that stop at the
  page; a signed-in viewer fell back to `ListPublicVideosSorted`, which builds
  and sorts every listed row (1,011 ms mean in the baseline table).
- **Change:** `ListPublicVideosRecentViewer` merges the public ordering index
  with a new partial one for internal videos and stops at LIMIT;
  `ListPublicVideosRankedViewer` picks the page on narrow rows and hydrates by
  primary key; `CountPublicVideosViewer` counts listed rows from an index and
  subtracts the excluded ones. Migration 0209 adds three small partial indexes.
  Scope `all` and any tag/category/language filter keep the general statement.
- **Equivalence:** `TestListPublicMatchesTheGeneralStatement` now runs every
  page shape for the signed-in request against the general statement, with a
  viewer who mutes, blocks and has a per-flag policy (a nil-viewer mutation
  fails it in 40 places). Old and new binaries returned identical bodies for
  recent, recent offset 240, trending, popular offset 48 and name.
- **Measured** (c=8, 8 s, binaries on the same database, box shared with
  other load):

  | signed-in `GET /videos?limit=24` | req/s | p50 | p99 |
  |---|---:|---:|---:|
  | recent, before | 3.2 | 2.14 s | 3.74 s |
  | recent, after | 66.5 | 113 ms | 208 ms |
  | trending, before | 2.1 | 4.16 s | 4.87 s |
  | trending, after | 7.7 | 983 ms | 1.74 s |

  **~21x on recent, ~3.7x on trending.** Statement level (min of 5, shared
  box): recent 497 → 2.2 ms, count 77 → 20 ms, trending 1,335 → 214 ms.
- **What is left:** the count is now most of a recent page (an index-only
  scan of every listed row); the ranked sorts still read every listed row.
- **Status:** merged (`4e6b62b`).

### C5 — comment threads: a page no longer sorts the thread

- **Repo / PR:** vidra-core,
  [yegamble/vidra-core#44](https://github.com/yegamble/vidra-core/pull/44).
- **Hypothesis:** "pinned first, then newest" as one sort key forces a sort of
  the whole thread; signed in, each row was also checked against the viewer's
  mutes one by one.
- **Change:** the pin (at most one row) is read by key; the rest comes off the
  existing `(video_id, created_at)` index and stops at the page, limit/offset
  shifted by whether the pin is visible. Mutes/blocks are hashed sets. No
  index, parameter or row-shape change.
- **Equivalence:** `TestCommentPageMatchesTheReferenceStatement` keeps the
  previous SQL as the reference: 8 pin kinds × 3 viewers × reviewer flag × 10
  offsets × 6 limits on a thread with tied timestamps (a pin-shift mutation
  fails it 108 times). Bodies identical between binaries at offsets 0, 20, 1000.
- **Measured** (50,510-comment thread, c=8, 8 s, shared box):

  | `GET /videos/{id}/comments?limit=20` | req/s | p50 | p99 |
  |---|---:|---:|---:|
  | anonymous, before | 15.0 | 551 ms | 801 ms |
  | anonymous, after | 154 | 51 ms | 81 ms |
  | signed in, before | 8.4 | 947 ms | 1.19 s |
  | signed in, after | 112 | 72 ms | 106 ms |

  **~10x anonymous, ~13x signed in.** The list statement alone went 159 → 0.7
  ms; the count (11–16 ms, still visits the thread) is now the floor.
- **Regression accepted:** a 5–12 comment thread lists ~0.3 ms slower.
- **Status:** merged (`5c4179a`).

### C6 — channel page and related-videos fallback

- **Repo / PR:** vidra-core,
  [yegamble/vidra-core#45](https://github.com/yegamble/vidra-core/pull/45).
- **Hypothesis:** both statements rank every candidate to keep a handful: the
  channel page sorts the channel; the related fallback ranks channel ∪ category
  and probes all of `video_files`.
- **Change:** channel page: one plain-ORDER-BY branch per sort direction over
  a new `(channel_id, publication order, id)` index (migration 0210, 20 MB on a
  98 MB table). Related fallback: top N of the channel, and the category only
  for what is missing.
- **Equivalence:** `TestChannelAndRelatedListsMatchTheReferenceStatements`
  keeps both previous statements as references (mutations: 225 and 164
  failures). Bodies identical between binaries for five request shapes.
- **Measured** (anonymous, c=8, 8 s, shared box):

  | request | before req/s (p50) | after req/s (p50) |
  |---|---:|---:|
  | channel page, 10,655-video channel | 21 (401 ms) | 269 (28 ms) |
  | related rail, channel fills it | 6.2 (1.25 s) | 430 (18 ms) |
  | related rail, filled from a ~30k-video category | 6.4 (1.22 s) | 17 (437 ms) |

  **~13x, ~69x and ~2.7x.**
- **Not solved:** the category fill stays proportional to the category.
  Views live in another table, so no index gives "top by views in a category";
  bounding it needs a product decision (rank the fill by recency, or
  denormalise views).
- **Status:** merged (`0b4614f`).

### C7 — subscriptions feed: pick the page, then build the cards

- **Repo / PR:** vidra-core,
  [yegamble/vidra-core#46](https://github.com/yegamble/vidra-core/pull/46).
- **Hypothesis:** every video of every followed channel was built with its
  card joins before the sort.
- **Change:** the page is chosen on `(id, remote, listed_at)`; card data is
  joined for the page only. Predicates unchanged, local and remote halves.
- **Equivalence:** `TestSubscriptionFeedMatchesTheReferenceStatement` (7 pages
  × `local_only`, local and remote follows incl. pending, muted instance,
  blocked remote video; a tiebreak mutation fails it 8 times). Bodies identical
  between binaries at offsets 0, 240, 5000.
- **Measured** (viewer with 219 follows / 7,005 rows, c=8, 8 s, shared box):
  4.7 → 110 req/s, p50 1.45 s → 71 ms, p99 2.60 s → 134 ms. **~23x.**
- **Not solved:** it still reads every listed video of the followed channels
  to pick the page; C6's index could bound it in a follow-up.
- **Status:** merged (`f7e9b9a`).

### C8 — local search: candidates from the trigram indexes

- **Repo / PR:** vidra-core,
  [yegamble/vidra-core#48](https://github.com/yegamble/vidra-core/pull/48).
- **Hypothesis:** `title ILIKE '%q%' OR EXISTS (tag ILIKE '%q%')` can use
  neither trigram index, so the page statement and the count each read every
  public video, and card data was built for every match before `LIMIT`.
- **Change:** `SearchPublicVideos` / `CountSearchPublicVideos` take candidates
  from the trigram indexes as two disjoint arms (title | tag-only), filter
  those, order a narrow row, and build cards for the page only. Migration 0211
  adds trigram indexes on `video_tags.tag` and `remote_videos.title`
  (`fastupdate = off`). The previous statements stay verbatim as `…Scan`;
  `video.SearchPublic` sends a query with no run of three letters or digits
  to them, because without a trigram the index form walks the whole GIN index
  and measured slower.
- **Equivalence:** `TestLocalSearchMatchesTheScanStatements` compares the two
  forms in one snapshot over 15 queries × 2 viewers × hide on/off × 9 filters,
  all sorts and pages. Mutations (unlisted filter dropped, id tiebreak
  flipped, arms overlapping) fail it 478 / 201 / 235 times. 22 HTTP request
  shapes return identical bodies from the old and new binaries.
- **Measured** (c=8, 8 s, warm):

  | Search | before req/s | after req/s | before p50 | after p50 |
  |---|---:|---:|---:|---:|
  | common terms (3–6% of corpus), anonymous | 6.0 | 45.4 | 1.31 s | 132 ms |
  | common terms, signed in | 6.8 | 47.1 | 1.13 s | 129 ms |
  | rare terms (one match) | 8.3 | 836 | 915 ms | 9.3 ms |
  | no match | 11.4 | 1,228 | 635 ms | 6.3 ms |
  | two-character query (kept on the scan) | 4.1 | 3.9 | 1.89 s | 2.00 s |

- **Not solved:** cost is proportional to matches (about 2x for a term
  matching a quarter of the corpus); short queries gain nothing; the exact
  total is still computed.
- **Found in passing:** `?license=` filtered the search total but not the
  rows — [yegamble/vidra-core#50](https://github.com/yegamble/vidra-core/pull/50).
- **Status:** merged (`fdd6ed7`).

### C9 — feed and search totals stop at 10,000

vidra-core#52. The first cycle that changes behaviour, taken on the owner's
decision (decision 1 under "Scaling toward 100 million videos").

**Before.** Every feed and search request counted every matching row to fill
`total`. At 2M videos that was most of the newest feed's time.

**Change.** The count stops at 10,000, or one row past the requested page when
that is deeper. Up to there `total` is exact and the response is unchanged;
past it `total` is a floor and `total_is_lower_bound: true` says so. `total`
stays above offset + page length while more rows remain, so clients that page
on that comparison still reach every row. `CountPublicVideosViewer` went from
the add-and-subtract form to the page's own predicates, because the former
cannot stop early.

Signed-in requests, median of 5 sequential, previous binary vs this one:

| Request | 200k (ms) | 2M (ms) |
|---|---:|---:|
| newest feed | 32.9 → 21.2 | 132 → 19.1 |
| newest feed, offset 100,000 | 239 → 261 | 249 → 163 |
| trending | 283 → 270 | 1,733 → 1,758 |
| search, common term | 123 → 128 | 1,524 → 974 |
| search, rare term | 11.7 → 8.8 | 33.0 → 34.0 |

The newest feed now takes the same time at 200k and 2M. Trending is unchanged:
ranking every video dominates it. Common-term search still ranks every match.
Count statements alone at 2M (warm): anonymous feed ~410 → 5–8 ms, signed-in
feed ~114 → 10 ms, a category holding a sixth of the corpus ~420 → 76 ms,
common term ~635 → 140 ms, two characters ~11 s → 4.1–4.5 s (its tag check
still reads every tag before the first row).

**Not improved.** A filter matching fewer than 10,000 videos still reads the
whole table (~600 ms at 2M for a category with none): the cap only helps when
there is something to stop at. That needs an index led by the filter column.

**Plan stability.** Prepared statements can fall back to a generic plan that
does not know where the count stops. Forced at 2M, the feed and search counts
are as fast or faster that way; the category count is slower (~86 → ~290 ms)
but still under the uncapped one.

**Equivalence.** Everything except `total` and the flag is identical between
the two binaries for every request that returned a page. The feed test still
compares rows and totals with the general statement, and removing the
video-block predicate from the rewritten viewer count fails it 50 times. A new
integration test holds all five statements to min(rows, stop).

### C10 — trending reads a precomputed order

vidra-core#54, on the owner's decision (decision 3 under "Scaling toward 100
million videos"): trending may be a few minutes old.

**Before.** The score divides views by age, so it changes with `now()` and no
index can hold it. Every request scored every listed video.

**Change.** `trending_videos` (migration 0212) holds the first 10,000 ids in
trending order. A leader-gated worker rewrites it every 5 minutes in one
statement. Privacy, blocks, mutes and the sensitive policy are still checked on
every read, so a takedown never waits for a refresh. An instance with 10,000
listed videos or fewer has no stored order and ranks live as before; so does
any page the stored order cannot fill.

Median of 5, previous binary vs this one:

| Trending request | 200k (ms) | 2M (ms) |
|---|---:|---:|
| first page, signed in | 236 → 23 | 1,332 → 20 |
| offset 480 | 250 → 28 | 1,663 → 26 |
| offset 9,900 | 283 → 92 | 1,339 → 92 |
| offset 10,000 (still live) | 253 → 244 | 1,517 → 1,626 |
| anonymous, uncached | 205 → 17 | 1,471 → 15 |

**Cost.** One refresh takes ~0.55 s at 200k and ~4.6 s at 2M, about 1.5% of one
core. It is slower than one live ranking because Postgres does not parallelise
a statement that writes. It grows with the corpus: extrapolated to 100M it is
minutes per refresh, so that size needs a cheaper way to pick candidates.

**Equivalence.** Inside one transaction, where `now()` stands still, the stored
order pages exactly like the live statement for anonymous and signed-in viewers
under both sensitive policies. The same test hides videos after a refresh and
checks they are gone at once. Between refreshes the order drifts: at 2M,
seconds after one, the first page was identical and the page at offset 9,900
shared 23 of 24 videos.

**Unchanged.** Trending filtered by tag, category or language, trending with
`scope=all`, and the most-viewed and name sorts (most viewed changed in C11)
still rank every video per request.

### C11 — most viewed reads a precomputed order

vidra-core#55, on the owner's decision: most viewed may be a few minutes old,
like trending. Views and the date tiebreak live in different tables, so no
single index holds the order and every request ranked every listed video.

**Change.** `popular_videos` (migration 0213) and the C10 worker, with the same
rules: visibility checked on every read, live ranking for instances with 10,000
listed videos or fewer and for any page the stored order cannot fill. The view
counts on the cards stay live.

Median of 5, binary with C10 vs this one. These ran in a restarted container
that is faster than the one C10 was timed in, so compare within a table only:

| Most-viewed request | 200k (ms) | 2M (ms) |
|---|---:|---:|
| first page, signed in | 134 → 15 | 841 → 15 |
| offset 480 | 137 → 18 | 840 → 19 |
| offset 9,900 | 148 → 55 | 893 → 74 |
| offset 10,000 (still live) | 153 → 151 | 891 → 880 |
| anonymous, uncached | 95 → 11 | 789 → 10 |

**Cost.** One refresh takes ~0.28 s at 200k and ~2 s at 2M. The first one after
a cold start took 4.6 s and 32 s.

**Equivalence.** The C10 test now runs for both orders. Trending did not move
(14.5 → 14.2 ms and 14.9 → 14.6 ms).

### C12 — vidra-search home: indexed newest, stored trending and most viewed

- **Repo / PRs:** vidra-search,
  [yegamble/vidra-search#121](https://github.com/yegamble/vidra-search/pull/121) and
  [yegamble/vidra-search#122](https://github.com/yegamble/vidra-search/pull/122).
- **Hypothesis:** home reads every eligible document three times: newest,
  trending, most viewed.
- **Change:** newest reads two partial indexes (migration 0022) and stays exact.
  Trending (per language) and most viewed keep their first 500 in a table
  rewritten every five minutes (0023), above 10,000 eligible videos.
- **Approved change:** those two orders can be about five minutes old.
  Eligibility and sensitivity are checked on every request.
- **Measured** (vidra-search over HTTP, median of 5, old and new each on their
  own schema): at 2M 1,013 ms → 747 ms (indexes), then 826 → 19 ms (stored
  orders, separate run). At 200k 133 → 100 ms, then 107 → 18 ms.
- **Equivalence:** identical ids in identical order; tests hold each statement
  to the one it replaced.
- **Cost:** 156 MB of index at 2M; a refresh takes 0.7 s at 200k and 7 s at 2M.
- **Not chosen:** an index on views. It would end HOT updates, so every view
  count update would also rewrite that row's GIN entries.

### C13 — vidra-search suggestions: walk titles, store tag counts

- **Repo / PRs:** vidra-search,
  [yegamble/vidra-search#123](https://github.com/yegamble/vidra-search/pull/123) and
  [yegamble/vidra-search#124](https://github.com/yegamble/vidra-search/pull/124).
- **Hypothesis:** each keystroke sorts every title under the prefix and counts
  the tags of every document.
- **Change:** titles walk the existing index one distinct title at a time, with
  nothing stored. Tag counts are stored every five minutes (0024), above 10,000
  eligible videos; approved on the same terms as C12.
- **Measured** (over HTTP, suggestion cache flushed, median of 7 and 3):

  | typed | 200k | 2M |
  |---|---:|---:|
  | "s" | 184 → 5.1 ms | 2,819 → 5.1 ms |
  | "sun" | 91 → 3.3 ms | 1,115 → 4.0 ms |
  | "sunset la" | 61 → 3.5 ms | 501 → 4.1 ms |
  | "sunsett" (misspelled) | 87 → 33 ms | 639 → 279 ms |

- **Equivalence:** identical suggestions in identical order. On a glibc or ICU
  database collation a prefix with more than 15 matching titles can offer a
  different 15, because titles now always come in byte order.
- **Cost:** a refresh takes 0.6 s at 200k and ~13 s at 2M.
- **Still over the limit:** the misspelled word, in a corpus where every word is
  common.

**C12 and C13 through core, at 2M, warm:** suggestions went from none after
254 ms to 10 in 14 ms. Home went from core's fallback after 820 ms to
vidra-search in 31 ms. Related videos and very common searches still end in the
fallback, and enough of those failures still open the search breaker.

**Limit of both.** Refreshes grow with the catalogue and a job may run for two
minutes. Extrapolating, tag counts would stop updating somewhere around 18M
videos and the home orders around 30M. 100M needs incremental counts.

### C14 — vidra-search: one pass per search

- **Repo / PR:** vidra-search,
  [yegamble/vidra-search#125](https://github.com/yegamble/vidra-search/pull/125).
- **Hypothesis:** a common word tests every title for similarity, twice (page
  and total), and scores its matches in one process.
- **Change:** one statement returns the page and the exact total. Each kind of
  match is its own branch with its own index. Very short queries start from an
  index on each title's trigram count (migration 0025). Sessions use
  `parallel_tuple_cost=0` and `work_mem=16MB`.
- **Measured** (over HTTP, 2M): word in 7% of titles 6,019 → 823 ms; two words
  3,404 → 762 ms; two letters 6,525 → 2.9 ms; word in 1% 262 → 122 ms; word in
  every description 20.4 → 6.0 s. The settings alone took related videos from
  2,382 to 1,156 ms.
- **Equivalence:** order, scores and totals held to the previous statement over
  29 queries and 7 filters.
- **Tried on the way:** without the settings Postgres scored in one process and
  "two words" stayed at ~3 s. Letting longer queries use the trigram-count index
  made them slower (up to 10 s).
- **Not solved:** through core the 7% word still misses the 800 ms limit and
  ends in the fallback (2.4 s). About half the remaining time is reading 139,000
  matching rows, so going lower means not ranking every match: a decision.
  Related videos (1.2 s) also still misses it. Advanced mode is unchanged.

### C15 — vidra-search: rank part of a very common word's matches

- **Repo / PR:** vidra-search,
  [yegamble/vidra-search#126](https://github.com/yegamble/vidra-search/pull/126).
- **Contract change, approved by the maintainer:** when a query's words are in
  50,000 documents or more, only the matches among the 50,000 newest and 20,000
  most viewed documents (at most 5,000 from each), plus exact titles, are ranked.
  The total becomes "at least 50,000" and paging ends with the ranked matches.
  Every other search stays exact.
- **Change:** a capped count decides; a new `popular_documents` list (migration
  0026, 5-minute job, 1.3 s at 2M) holds the most viewed. Sessions also use
  `parallel_setup_cost=100`.
- **Measured** (over HTTP, 2M, noise about ±100 ms): word in 7% of titles
  912 → 440 ms; two words 800 → 615 ms; full title 881 → 563 ms; word in every
  description 6,588 → 581 ms. All are under core's 800 ms limit.
- **Quality:** first pages identical to ranking everything. With the catalogue
  aged by three years, 24, 24 and 18 of the true top 24 were kept, with mean
  scores equal to within 0.0002. Synthetic data: a real catalogue may differ.
- **Tried on the way:** the newest matches with the 500 most viewed kept only 3
  of 24 on the aged catalogue. Adding the shortest titles cost 70 to 270 ms and
  gained nothing once the most-viewed list was deep. 50,000 most viewed instead
  of 20,000 cost up to 0.5 s more.
- **Through core** the 7% word is now answered by vidra-search. The 1.0 to 1.2 s
  first recorded here was a cold measurement, and blaming core's count for it was
  wrong: warm it is about 0.6 s, of which the count is 0.09 s (see C16).

### C16 — vidra-core: count while vidra-search ranks

- **Repo / PR:** vidra-core,
  [yegamble/vidra-core#57](https://github.com/yegamble/vidra-core/pull/57).
- **Profile:** of 650 ms for the 7% word, vidra-search took 540, core's count 92
  and reading the page 4. The count stops at 10,000 rows, so it was never the
  half second C15 supposed.
- **Change:** the count runs beside the call to vidra-search instead of after it.
  It is cancelled if vidra-search does not answer. Same total, same response.
- **Measured** (through core, 2M, signed in, warm, interleaved): word in 7% of
  titles 580 → 522 ms; two words 591 → 530; word in 1% 163 → 139; word in 0.1%
  44 → 39.
- **Tradeoff:** a search can hold two database connections at once.
- **Remaining:** a cold database. After a restart the first common searches pass
  the 800 ms limit, and five in a row put core on its own search for 30 seconds
  (1.8 s for the 7% word). What is left when warm is vidra-search's own ranking.

### C17 — Postgres: reload the cache after a restart

- **Repo:** this one; `docker-compose.prod.yml` loads `pg_prewarm`.
- **Problem:** after a restart nothing is in memory. Common searches pass core's
  800 ms limit, are cancelled and fall back to core's own search, repeatedly.
- **Change:** Postgres saves the list of cached blocks every five minutes and at
  shutdown, and reads those blocks back at start.
- **Measured** through core at 2M: Postgres stopped, OS cache dropped, started,
  then one search a second over six searches (four common, two rare), with
  Postgres 18's read-ahead default (`effective_io_concurrency=16`):

| shared_buffers | | not answered by vidra-search | last miss |
|---|---|---:|---:|
| 2 GB, run 1 | before | 13 of 55 | 35 s |
| | after | 3 of 49 | 14 s |
| 2 GB, run 2 | before | 12 of 32 | 33 s |
| | after | 2 of 33 | 15 s |
| 512 MB | before | 13 of 55 | 35 s |
| | after | 13 of 45 | 35 s |

- **First search after a restart**, by when it arrives (the 7% word; each figure
  is one restart):

| setup | arrives after | before | after |
|---|---:|---:|---:|
| 2M videos, 2 GB | 10 s | 11.4 s, 12.4 s | 0.51 s, 0.47 s |
| 2M videos, 2 GB | 5 s | not measured | 3.9 s |
| 2M videos, 2 GB | 0 s | 9.3 s, 10.6 s | 7.7 s, 11.9 s, 13.1 s (no gain) |
| 2M videos, 512 MB | 10 s | 14.3 s | 9.8 s |
| 200,000 videos, 512 MB | 10 s | 1.07 s, 0.97 s | 0.17 s, 0.14 s |

  This section first said the first search was not fixed. That was only true of a
  search arriving during the reload (about 8 s at 2 GB), which is all the first
  test sent.
- **Why it is slow during the reload:** core's own search reads 87,000 pages
  (680 MB) for the 7% word, from the same disk the reload is reading.
- **Little gain at 512 MB with 2M videos:** the data does not fit.
- **Still open:** five misses in a row keep core on its own search for 30
  seconds, for rare words too.
- **A test mistake worth knowing:** warming up through core straight after a cold
  start trips that 30-second switch, and every later search then measures the
  fallback. Load the database files first. It may also explain an earlier
  200,000-video run where all 25 searches fell back.
- **Correction to my first numbers:** Postgres 16 here reads ahead 1 block, which
  made "before" look like 108 s. The table uses 18's default instead.
- **Tradeoff:** the deploy that first carries it restarts Postgres once, and that
  restart is still cold.
- The real `postgres:18-alpine` image (18.7) was started with the setting and
  reloaded its cache on the second start. Timings are from Postgres 16.

### C18 — vidra-search: advanced search, related videos, common words

Three separate changes, each returning the same results as before.

- **Advanced search**
  ([yegamble/vidra-search#127](https://github.com/yegamble/vidra-search/pull/127)):
  recall read the table twice and computed every column for every match before
  keeping 500. It now picks the 500 first, one index per kind of match.
- **Related videos**
  ([yegamble/vidra-search#128](https://github.com/yegamble/vidra-search/pull/128)):
  shared tags were compared as sets for each of 680,000 candidates. They are now
  simply counted.
- **Common words**
  ([yegamble/vidra-search#129](https://github.com/yegamble/vidra-search/pull/129)):
  a query that was common last time is ranked while it is counted, not after. The
  count still decides.

Median of 3 to 7 requests straight to vidra-search, warm, 2M videos unless stated.
Where a second session measured the three together, both are given:

| | before | after |
|---|---:|---:|
| advanced, word in 7% of titles | 2,734 / 4,624 ms | 691 / 685 ms |
| advanced, two words | 2,501 ms | 686 ms |
| advanced, word in 1% | 274 ms | 142 ms |
| advanced, word in every description | 42.1 s | 2.1 s |
| advanced, two letters | 5.1 s | 17 ms |
| related videos | 2,791 / 2,379 ms | 1,148 / 1,011 ms |
| related videos, 200,000 videos | 244 / 210 ms | 108 / 91 ms |
| word in 7% of titles | 522 / 412 ms | 306 / 310 ms |
| two words | 687 / 504 ms | 480 / 424 ms |
| word in every description | 750 / 551 ms | 480 / 323 ms |

- **Tradeoff:** a repeated common search uses two database connections at once.
- **Limits:** the first search for a common word after a restart is not faster.
  Words below 50,000 matches are unchanged.
- **Tried and dropped:** related videos from tag matches alone (no faster with
  popular tags); `UNION ALL` in the common-word statement (no difference); a small
  `parallel_tuple_cost` (no difference); limiting misspelt words by title length
  (Postgres expects 200 candidates where there are 66,667, so it never used the
  second index).
- **Remaining at 2M:** related videos and advanced search for a word in nearly
  every video still pass core's 800 ms limit. Misspelt words take about 0.4 s, and
  as suggestions pass the 250 ms limit.

### C19 — vidra-search: related videos from close matches first

[yegamble/vidra-search#130](https://github.com/yegamble/vidra-search/pull/130).
Related videos read every video sharing the category or the language, 680,000 of
2M. A score of 3 or more needs a shared tag plus both of those, or two shared
tags, so those videos are now found from indexes first. The full statement runs
only when they do not fill the page. Results are unchanged.

Straight to vidra-search, warm, two requests for each of 20 random videos:

| | before | after |
|---|---:|---:|
| 2M videos, p50 | 721 ms | 341 ms |
| 2M videos, p95 | 865 ms | 569 ms |
| 2M videos, over core's 800 ms limit | 7 of 40 | 0 of 40 |
| 200,000 videos, p50 | 80 ms | 28 ms |

- **Correction to C18:** its related figures are for one video. Across 20, most
  requests already met the limit; about one in six did not.
- **Cost:** migration 0027 adds an index on category and language: 13 MB at 2M
  videos and 0.3% more write-ahead log per update. Building it blocks writes to the
  search index for 2 to 24 s.
- **Tried without the index:** p50 about 0.5 s, and five popular tags got slower
  (0.8 to 1.2 s).
- **Not faster:** a video with no tags or one unique tag (0.5 to 0.6 s at 2M).
  Five very popular tags break even at about 0.8 s, right at the limit.

### C20 — vidra-core: slow or abandoned requests are not an outage

[yegamble/vidra-core#58](https://github.com/yegamble/vidra-core/pull/58). Core
stops calling vidra-search after five failed calls in a row and serves everyone
from its own slower search for 30 seconds. Timeouts counted as failures, and so did
requests a viewer abandoned by typing on, so one viewer could cause it.

An abandoned request no longer counts, 20 timeouts in a row stop only their own
kind of call, and real failures still stop everything after five.

Real core and vidra-search at 2M videos, warm. One viewer types six letters, then
others search for a common word:

| | before | after |
|---|---:|---:|
| six slow suggestions first | 1,426 ms (fallback) | 438 ms |
| six abandoned suggestions first | 1,351 ms (fallback) | 533 ms |
| vidra-search killed, any search | about 20 ms | about 20 ms |

The first two rows are single requests; what matters is which search answered.
Rarer words were quicker from the fallback (25 ms against 134 ms for a word in 1%).

- **Tradeoff:** if vidra-search hangs without refusing connections, up to 20 calls of
  each kind wait out their timeout instead of 5. The health probe also notices.

### C21 — vidra-search: misspelt words rejected by the title index

[yegamble/vidra-search#131](https://github.com/yegamble/vidra-search/pull/131). A
misspelt word made search and suggestions read every title containing most of it
(66,667 of 2M for "sunsett") and reject nearly all. A title much longer or shorter
than the query cannot be similar enough, so the title index now also holds each
title's trigram count and rejects those itself. Results are unchanged.

Median of 3, straight to vidra-search, warm, 2M videos:

| | suggestions before | after | search before | after |
|---|---:|---:|---:|---:|
| sunsett | 261 ms | 30 ms | 296 ms | 90 ms |
| quoka | 684 ms | 38 ms | 671 ms | 106 ms |
| acustic | 187 ms | 22 ms | 273 ms | 27 ms |
| restoratoin | 598 ms | 163 ms | 548 ms | 306 ms |
| sunset lanch | 888 ms | 502 ms | 511 ms | 516 ms |
| morning cofee rutine | 405 ms | 409 ms | 411 ms | 400 ms |

- **Correction:** the time limit was not the main reason a misspelt word shows no
  suggestions. Whole titles are compared with the word, and a title of several
  words is rarely similar enough: five of these six find nothing at any speed.
- **Cost:** migration 0028 replaces the title index (145 MB, was 152 MB). Updates cost
  the same. Building it blocks writes to the search index for 22 s at 2M.
- **Tried and dropped:** `generate_series` for the possible counts (it kept the
  search out of parallel workers: 527 to 1,113 ms for "sunset lanch"); the same check
  for long queries (15 to 20% slower, as nearly any title qualifies).
- **Remaining:** misspelt phrases still pass the 250 ms suggestion limit. Comparing
  with single words instead of titles would find "sunset" for "sunsett"; in a trial
  over 500,000 words it took under 1 ms. It would change results, so it is not built.

### C22 — vidra-search: misspelt words are corrected

[yegamble/vidra-search#132](https://github.com/yegamble/vidra-search/pull/132).
**Changes results, approved by the owner.** C21 made misspelt words fast, but most
still suggested nothing. When nothing starts with what was typed, each misspelt word
is now replaced by the closest word used in titles, and titles starting with the
result are suggested. Anything that matches as typed is unaffected; so is search.

Median of 5, straight to vidra-search, warm, 2M videos:

| | before | after |
|---|---:|---:|
| sunsett | 30 ms, nothing | 6 ms, 10 titles |
| sunset lanch | 513 ms, 10 titles | 4 ms, 10 titles |
| restoratoin (no title starts with "restoration") | 169 ms, nothing | 167 ms, nothing |
| sunset | 3.8 ms | 3.0 ms |

Through vidra-core, "sunsett" went from nothing after 250 ms to 10 titles in 11 ms.

- **Cost:** a job lists the words every 15 minutes: 4.5 s at 2M, from the split words
  the search index already holds. Splitting the titles again took 17 s. The test
  titles use only 109 words; with 470,000 the list takes 55 MB and a correction adds
  at most about 2 ms.
- **Remaining:** a word with no close match still takes as long as in C21. Only titles
  that *start* with the corrected words are suggested.
- **Correction:** this first said "restoration" was not in the data. It is, but no
  title starts with it.

### C23 — searches for misspelt words are corrected

yegamble/vidra-search#133, yegamble/vidra-core#59 and #60, yegamble/vidra-user#68.
**Changes results, approved by the owner.** A search that matches nothing is answered
for its misspelt words corrected, by the rules of C22, and the page says so.

Straight to vidra-search, warm, 2M videos, simple mode, median of 6:

| | correct spelling | misspelt |
|---|---:|---:|
| sunset / sunsett | 280 ms | 264 ms |
| restoration / restoratoin | 347 ms | 438 ms |
| coffee / cofee | 251 ms | 260 ms |

Before, the misspelt searches found nothing. Through vidra-core "sunsett" now takes
about 220 ms.

- **Tried and dropped:** searching for the correction only after the typed words had
  failed. "restoratoin" then took about 900 ms, over the 800 ms vidra-core waits. Both
  now run at once, and the correction is cancelled if the typed words match.
- **Cost:** one small lookup per search, and a second search for a query with a
  misspelt word that matches anyway.
- **Also fixed:** a mistake many viewers had searched for switched off the correction in
  suggestions; and vidra-core could report 0 results above a full page, as it counts
  exact phrases only. It now reports at least what is listed.
- **Remaining:** right after a restart, with a cold database, a corrected search can
  still pass 800 ms and find nothing. "sunset lanch" (0.6 s) is slow but not corrected:
  it matches similar titles as typed.

## Combined result (baseline binary vs C1 + C3–C7, one session)

Both binaries on the same database (migrations 0209/0210 applied, so the
"before" column already benefits from the new indexes where its statements
can use them), run back to back, c=8, 8 s per route, warm buffers. C2 lives
in vidra-search and is not in this table.

| Route | before req/s | after req/s | before p50 / p99 | after p50 / p99 | ratio |
|---|---:|---:|---:|---:|---:|
| anon feed, recent (cache hit) | 3,311 | 19,064 | 2.03 / 7.52 ms | 0.29 / 2.52 ms | 5.8x |
| anon feed, trending (cache hit) | 3,334 | 20,166 | 1.96 / 7.65 ms | 0.27 / 2.40 ms | 6.0x |
| anon comments, 50k thread | 15.1 | 273 | 556 / 640 ms | 28 / 57 ms | 18x |
| anon channel videos (large channel) | 30.2 | 474 | 274 / 409 ms | 16 / 35 ms | 16x |
| anon related videos (channel fills the rail) | 8.2 | 685 | 956 ms / 1.50 s | 11 / 25 ms | 84x |
| signed-in feed, recent | 2.3 | 86.5 | 3.39 / 3.85 s | 88 / 164 ms | 38x |
| signed-in feed, trending | 1.8 | 8.1 | 4.19 / 4.47 s | 928 ms / 1.52 s | 4.5x |
| signed-in subscriptions feed | 8.1 | 173 | 754 ms / 2.00 s | 45 / 82 ms | 21x |
| signed-in subscriptions list | 798 | 1,451 | 9.4 / 22.8 ms | 5.2 / 12.1 ms | 1.8x |
| anon search, 10 rotating terms | 3.6 | 4.2 | 2.14 / 2.88 s | 1.77 / 2.29 s | unchanged (noise) |
| signed-in search | 4.0 | 5.3 | 1.87 / 2.49 s | 1.42 / 2.01 s | unchanged (noise) |
| anon video detail | 1,854 | 2,252 | 3.98 / 11.6 ms | 3.25 / 9.31 ms | unchanged (noise) |
| signed-in video detail | 1,951 | 1,937 | 3.81 / 10.4 ms | 3.84 / 10.2 ms | unchanged |
| signed-in watch history | 332 | 320 | 23.5 / 45.3 ms | 24.3 / 45.2 ms | unchanged |

Nothing reached 1,000x. The largest measured end-to-end gain is 84x, on one
shape of one route; the routes that were already fast, and search, did not
move. The per-cycle tables above were taken earlier in the session under
heavier background load, which is why their absolute numbers are lower.

## Cold cache and CPU per request (baseline vs C1 + C3–C8)

**Cold.** Postgres restarted, OS page cache dropped, fresh api process; the
first request to each route, then the third. Two runs each; the table shows
run 1 (run 2 was within 20%). Routes run in this order, so later rows find
shared pages already read by earlier ones.

| Route | before, first / third | after, first / third |
|---|---:|---:|
| anon feed, recent | 185 / 1.5 ms | 213 / 0.6 ms |
| signed-in feed, recent | 633 / 469 ms | 57 / 32 ms |
| signed-in feed, trending | 533 ms / 1.95 s | 307 / 231 ms |
| signed-in search, common term | 656 / 601 ms | 124 / 87 ms |
| signed-in search, rare term | 504 / 549 ms | 15 / 23 ms |
| comments, 50k thread | 228 / 135 ms | 150 / 34 ms |
| channel videos | 124 / 114 ms | 41 / 27 ms |
| related videos | 251 / 224 ms | 21 / 9 ms |
| subscriptions feed | 263 / 256 ms | 92 / 37 ms |

The cold penalty is small because the whole database is 1.3 GB and is back in
memory within a few requests; this does not exercise a corpus larger than RAM.
The baseline's trending feed being slower on the third request than the first
was reproducible and is not explained.

**CPU per request** (c=8, 5 s, warm; Postgres figure sums every backend and
parallel worker):

| Route | api CPU before → after | Postgres CPU before → after |
|---|---:|---:|
| anon feed, cache hit | 0.43 → 0.07 ms | 0.15 → 0.00 ms |
| signed-in feed, recent | 2.38 → 1.56 ms | 1,113 → 41.5 ms |
| signed-in search, common | 2.26 → 2.07 ms | 729 → 81.5 ms |
| signed-in search, rare | 1.62 → 0.65 ms | 562 → 6.4 ms |
| comments, 50k thread | 1.45 → 0.72 ms | 175 → 11.2 ms |
| channel videos | 1.70 → 0.97 ms | 103 → 7.8 ms |
| related videos | 1.80 → 0.70 ms | 418 → 3.7 ms |
| subscriptions feed | 2.86 → 1.23 ms | 511 → 16.3 ms |
| signed-in video detail | 0.57 → 0.57 ms | 0.59 → 0.59 ms |

API peak resident memory was 52 MB for both binaries. Database CPU is the
cost per operation on these routes; the Go process was never the constraint.
Allocations per request were not measured.

## Scaling toward 100 million videos

The corpus was grown tenfold with the same formulas (2M videos, 50k channels,
200k users, 5.2M tags; same term frequencies, privacy mix and channel skew;
4.8 GB) and every route timed on both sizes with the current binary: median
of 5 sequential signed-in requests after 2 warm-ups. 100M was not built —
it would be roughly 200 GB before comments and does not fit this machine.

| Route | 200k | 2M | growth | what grows |
|---|---:|---:|---:|---|
| video detail | 3.0 ms | 4.1 ms | flat | — |
| my videos | 3.1 ms | 3.2 ms | flat | — |
| related videos | 8.6 ms | 11.0 ms | flat | — |
| watch history | 15.5 ms | 16.9 ms | flat | — |
| comments, 50k thread | 27.8 ms | 27.7 ms | flat | — |
| channel videos | 23.0 ms | 29.2 ms | flat | — |
| subscriptions feed | 30.5 ms | 56.8 ms | 1.9x | follows scaled with the corpus |
| search, rare term | 9.4 ms | 30.4 ms | 3.2x | trigram posting lists |
| feed, recent | 28.2 ms | 118 ms | 4.2x | the exact total |
| feed, most viewed | 28.8 ms | 105 ms | 3.6x | the exact total |
| feed, recent, offset 500,000 | 179 ms | 461 ms | 2.6x | OFFSET walks the skipped rows |
| feed, trending | 233 ms | 1.41 s | 6.0x | scores every listed video |
| feed, one category (no matches) | 73.9 ms | 487 ms | 6.6x | reads the whole table |
| search, common term (3% of titles) | 95.5 ms | 1.36 s | 14x | one row of work per match, twice |
| search, two characters | 1.12 s | 12.8 s | 11x | reads the whole corpus, twice |

Mean statement times at 2M: `ListPublicVideosRankedViewer` 1,524 ms;
`CountPublicVideosViewer` 112 ms (the page itself, at offset 0, is a few ms);
`ListPublicVideosSorted` 244 ms and `CountPublicVideosSorted` 241 ms;
`SearchPublicVideos` ~680 ms and `CountSearchPublicVideos` ~570 ms for a
common term. Index builds at 2M: the C6 listing index 2.2 s, the title
trigram index 18.6 s, the tag trigram index 10.2 s — all plain
`CREATE INDEX`, which blocks writes for that long. Seeding ran at ~1M videos
per 6–7 minutes with every index in place.

The table predates C9 to C11. The category row was first recorded as a normal
category request; the category id used matches no video in this corpus, so it
measures the empty case.

**Reading it.** Everything that is a lookup or a bounded page is already
independent of corpus size. Everything that counts, ranks or matches across
the corpus grows with it, and none of that is fixable by a better plan alone:
the work is in what the API promises. Extrapolating the 2M figures linearly
to 100M (an estimate, not a measurement, and optimistic — at that size the
data no longer fits in memory): the home feed's total alone is ~5 s, trending
~70 s, a common search term ~70 s, a two-character search ~10 minutes.

### vidra-search at 2M videos

This is the state before C12 to C15, which fixed home, suggestions and most
searches.

Measured 2026-12-23 at vidra-search `387c088`, unmodified. The index was
rebuilt from the two corpora above (2M documents, 2.3 GB with indexes), workers
off, Postgres 16 with 512 MB of shared buffers. Each figure is one of 1 to 3
sequential signed internal requests after a warm-up (median where 3), with the
suggestion cache flushed before every request.

Core allows 800 ms for search and recommendations and 250 ms for suggestions,
and stops calling an endpoint group for 30 s after five failures in a row. So
past those limits the service is unavailable, not slow. **Bold** is over the
limit.

| Request | 200k | 2M |
|---|---:|---:|
| search, word in 0.1% of titles | 5.9 ms | 28 ms |
| search, word in 1% of titles | 25 ms | 192 ms |
| search, unique word | 22 ms | 213 ms |
| search, no match | 1.9 ms | 15 ms |
| search, word in 7% of titles | 143 ms | **5.2 s** |
| search, two words | 163 ms | **2.5 s** |
| search, a full title | 97 ms | **1.0 s** |
| search, misspelled word (no results) | 72 ms | 495 ms |
| search, two letters (no results) | 662 ms | **6.1 s** |
| search, word in every description | **1.8 s** | **21 s** |
| advanced search, word in 7% of titles | 201 ms | **5.5 s** |
| suggestions for "s" | 206 ms | **3.2 s** |
| suggestions for "sun" | 105 ms | **1.1 s** |
| related videos | 201 ms | **2.2 s** |
| home recommendations | 186 ms | **1.2 s** |

The corpus vocabulary is about 110 words, each in roughly 7% of titles, so its
own words are all unusually common. The 1% and 0.1% words were added to the
index for this test. The multi-word, full-title and misspelled rows are
therefore worst cases.

**Through core, at 2M.** A 1% search is answered by vidra-search in 243 ms. Home
and related recommendations wait out the 800 ms, then come from core's SQL
fallback (`source=fallback`), at ~0.8 s. Suggestions come back **empty** after
250 ms: they have no fallback. A 7% search waits, then takes the fallback, 2.4 s
in all. After several of those, an ordinary search was also served by the
fallback, because the breaker was open. At 200k every one of these was served by
vidra-search.

**Where the time goes at 2M:**

- **Search** reads and tests every document, once for the page and again for
  the exact total. For the 7% word the total alone is ~2.3 s.
- **The typo match dominates short terms.** For "sunset" the trigram index
  offers 66,667 titles and the 0.3 similarity test keeps 8. For "su" it offers
  650,001, keeps none, and takes ~6 s.
- **Suggestions** unnest the tags of every document to count the matching ones
  (0.8 s), and sort every title under the prefix to return 20.
- **Related** scores every document that shares a language or category with the
  seed: 687,000 of them, 2.4 s.
- **Home** reads every document twice, for trending (0.6 s) and newest (0.4 s).

**Tried, not built.** An index on each title's trigram count excludes titles too
long to reach the similarity threshold, without losing a result. The index is
13 MB and builds in 5 s. Added as a plain condition it took the "sunset" typo
match from 530 to 318 ms but left "su" at ~6 s: Postgres still starts from the
trigram index. It needs a statement that starts from the count for short terms.

**Decisions the next cycles need** (each changes behaviour; 1 and 3 have been
taken):

1. **Totals.** Every list returns an exact, per-viewer `COUNT(*)`. Options: a
   capped total ("10,000+", as `total_is_lower_bound` already does for
   vidra-search results), a short-lived cached total, or counters maintained
   on write. The first is the smallest and removes the largest cost.
   **Taken: capped at 10,000 on the public feed and video search, see C9.**
2. **Deep pages.** `offset` is linear in the offset. Keyset cursors make every
   page cost the same but change the paging contract.
3. **Trending.** The score depends on `now()`, so it cannot be indexed as
   written. A score recomputed on a schedule into an indexed column makes the
   feed a bounded read, at the price of a ranking that is minutes old.
   **Taken, as a stored top 10,000 rather than a column on every video: C10.**
4. **Local search.** Either require three characters, cap how many matches
   are ranked, or treat vidra-search as mandatory above some corpus size (it does
   not hold at 2M either, see above) and
   keep the SQL path as a degraded fallback.
5. **A statement timeout for the read path.** None is configured, so one
   short search at this scale holds a connection and a core for its whole
   duration.
6. **Index migrations.** `CREATE INDEX CONCURRENTLY` for large tables, which
   the migration runner has to support outside a transaction.

## Experiments that did not work

Kept here so they are not tried again without new information.

- **Search: one statement returning rows and total** (`count(*) OVER ()`).
  Matched the separate count in every case tried, but an empty page past the
  end carries no total, so it needs a fallback call; not shipped.
- **Search: `id IN (title ids UNION ALL tag ids)`.** Re-fetches videos and
  was slower than two disjoint arms.
- **Search: index form for short queries.** Slower than the scan (a
  two-character count: ~530 ms against ~310 ms); those stay on the scan.
- **Rewriting `CountSubscriptionVideos`.** 7.9 → 5.8 ms; not worth a second
  statement. Dropped.
- **One statement reading either stored feed order (C11).** Choosing the table
  by argument (`UNION ALL`) added 3-4 ms to trending, and its generic plan took
  100 ms at 200k against under 1 ms. Each order has its own statement.
- **Rewriting `CountPublicVideosByChannelVisible`.** Equivalent, but gave
  nothing beyond what C6's index already gives the existing SQL. Dropped.
- **Scan-based viewer count** (`CountPublicVideosViewerScan`). 77 → 52 ms;
  the subtractive form (20 ms) shipped instead, until C9 capped the count: a
  scan can stop early and the subtractive form cannot.
- **Specialising `vidra_sensitive_hidden` inline** (skipping the function for
  flag-less rows). Saves ~8 µs per sensitive row but duplicates what migration
  0173 calls the single definition. Not shipped; the function is called
  verbatim.
- **Feeds still ranked live.** `name`, plus trending and most viewed when
  filtered, with `scope=all`, or past the first 10,000 (C10, C11). They must
  read every listed row because the sort key is computed or lives in
  `video_view_counts`. A covering index for the ranking scan was not built.
- **Related-rail category fill.** 2.7x, still O(category) — see C6.
- **A bounded category fill by walking a global views index.** Rejected on
  paper: unbounded for rare categories and blind to videos with no view row.
- **Caching the anonymous video-detail payload.** The anonymous cache holds
  256 keys and empties when full; per-video keys would thrash it. Not built.
- **A false alarm worth recording:** an A/B "difference" on
  `?category=music` was both binaries returning the same 422 (the seed's
  categories are not valid taxonomy ids), differing only in `request_id`.

- **Related videos from stored candidates (not built).** Keep the most viewed
  documents per tag and per category and language, and score only those. On this
  corpus it returned exactly the same videos, but the corpus has only 89
  distinct tag sets. With independent, skewed tags at 200k (25 seeds) the median
  share of today's first 22 it found was 45% keeping 200 per tag (13 ms), and
  100% keeping 1,000 (67 ms), though as low as 14% for one seed. That changes
  results, not only their age, so it needs a decision.

## Remaining bottlenecks

Ranked by what was measured, largest first.

1. **Search on common and short terms** — after C8 a term matching 3–6% of
   the corpus is ~130 ms and a one- or two-character query is still ~2 s.
2. **Ranked feeds** — ~200 ms per statement, anonymous (hidden behind the 15 s
   cache) and signed in (not hidden).
3. **Exact totals.** After C4/C5 the `COUNT(*)` is the largest part of the
   signed-in feed (20 ms) and of a big comment thread (11–16 ms). Going lower
   means a maintained counter or an approximate total — a contract decision.
4. **Related-rail category fill** — see C6.
5. **Watch page payload** — 10–12 primary-key statements per request (2,610
   req/s today). Batching them into one round trip is the candidate; not done.
6. **The anonymous statements under a generic plan.** Measured during C4:
   `ListPublicVideosRecent` is 2.1 ms with a custom plan and 341 ms when
   Postgres switches to a generic one. The lateral-hydrate shape used in C4 is
   stable in both modes; applying it to the two anonymous statements is
   untested.
7. **Outside the database** (found in the audits, not measured here): media
   served from object storage through the Go process with HEAD+GET per
   segment; no compression of JSON or playlists at the edge (a real feed
   response compressed 17.5 KB → 2.9 KB in a test, but Caddy deliberately does
   not encode `/api` and the BREACH question needs a security decision);
   ffmpeg sharing the api's CPU quota; frontend serial auth chain and whole
   i18n catalogue in the first load. None of these were changed.

## Open questions

- **Postgres 18.** Production runs 18; every plan here was checked on 16.16.
  The equivalence tests run in CI against the CI database, so correctness is
  covered, but the timings are not confirmed on 18.
- **Corpus larger than memory.** The cold-cache run above cannot show it at
  200k videos.
- **Allocations per request** were not measured.
- **Quiet-box re-measurement.** From C1 on, the machine was shared with other
  work, so absolute numbers are depressed and ratios are the reliable part.
- **Index build locks.** Migrations 0209/0210 use plain `CREATE INDEX` like
  the existing ones; on a much larger `videos` table the write lock during the
  build should be planned for.
- **Environment-only test failures** when running `make ci` in this
  container: `TestDoctorOnAnEmptyDirectoryReportsRatherThanErrors` (needs a
  Docker daemon) and `TestSweepPutTempsUnreadableDirKeepsGoing` (needs a
  non-root user). Both fail identically on untouched code; CI is green.

