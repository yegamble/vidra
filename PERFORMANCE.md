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

- **Repo / branch:** vidra-core `perf/anon-feed-encoded-response`.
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
- **Status:** open — awaiting merge.

### C2 — recommendations: incremental MMR

- **Repo / PR:** vidra-search `perf/mmr-incremental`,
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
- **Status:** open — awaiting merge. `make ci` green locally.

### C3 — channel listings: image flags once per page

- **Repo / branch:** vidra-core `perf/batch-channel-image-flags`.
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
- **Status:** open — awaiting merge.

## Experiments that did not work

## Remaining bottlenecks

## Open questions
