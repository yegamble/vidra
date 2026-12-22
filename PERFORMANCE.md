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
- **Status:** open — awaiting merge.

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

## Experiments that did not work

Kept here so they are not tried again without new information.

- **Rewriting `CountSubscriptionVideos`.** 7.9 → 5.8 ms; not worth a second
  statement. Dropped.
- **Rewriting `CountPublicVideosByChannelVisible`.** Equivalent, but gave
  nothing beyond what C6's index already gives the existing SQL. Dropped.
- **Scan-based viewer count** (`CountPublicVideosViewerScan`). 77 → 52 ms;
  the subtractive form (20 ms) shipped instead.
- **Specialising `vidra_sensitive_hidden` inline** (skipping the function for
  flag-less rows). Saves ~8 µs per sensitive row but duplicates what migration
  0173 calls the single definition. Not shipped; the function is called
  verbatim.
- **Ranked feeds (trending / popular / name).** Only ~4x at the endpoint: they
  must read every listed row because the sort key is computed or lives in
  `video_view_counts`. A covering index for the ranking scan was not built.
- **Related-rail category fill.** 2.7x, still O(category) — see C6.
- **A bounded category fill by walking a global views index.** Rejected on
  paper: unbounded for rare categories and blind to videos with no view row.
- **Caching the anonymous video-detail payload.** The anonymous cache holds
  256 keys and empties when full; per-video keys would thrash it. Not built.
- **A false alarm worth recording:** an A/B "difference" on
  `?category=music` was both binaries returning the same 422 (the seed's
  categories are not valid taxonomy ids), differing only in `request_id`.

## Remaining bottlenecks

Ranked by what was measured, largest first.

1. **Search** (`SearchPublicVideos` 556 ms, `CountSearchPublicVideos` 355 ms
   mean; ~3.8 req/s at the endpoint). A rewrite is being prototyped; nothing
   is integrated or claimed yet.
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
- **Cold cache.** Every number above is warm-buffer. Cold-cache runs
  (restart Postgres, drop the page cache) have not been done.
- **CPU, memory, allocations per request and cost per operation** were not
  recorded per cycle; only the C1 CPU profile exists.
- **Quiet-box re-measurement.** From C1 on, the machine was shared with other
  work, so absolute numbers are depressed and ratios are the reliable part.
- **Index build locks.** Migrations 0209/0210 use plain `CREATE INDEX` like
  the existing ones; on a much larger `videos` table the write lock during the
  build should be planned for.
- **Environment-only test failures** when running `make ci` in this
  container: `TestDoctorOnAnEmptyDirectoryReportsRatherThanErrors` (needs a
  Docker daemon) and `TestSweepPutTempsUnreadableDirKeepsGoing` (needs a
  non-root user). Both fail identically on untouched code; CI is green.

