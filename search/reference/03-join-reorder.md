# Strategy 3 — Join reorder toward a small intermediate

Change which pair is joined first. The goal is a small intermediate: join the pair whose predicate keeps few rows, then attach later tables by index lookup on that small key set. A large intermediate that is filtered only at the top of the tree is the pattern to rewrite.

Hint: `LEADING(t1, t2, t3, ...)`. The first names are joined first. Every table in the join group appears once. A duplicated or missing alias makes TiDB ignore the hint and silently keep the original plan; check `SHOW WARNINGS` and the `EXPLAIN` spine.

`LEADING` does not by itself pick index join. If the new order still hash-joins two full scans, add `INL_JOIN` on the tables that should be probed from the small side. That combination is one edge when, and only when, `EXPLAIN` of `LEADING` alone still shows the full scans. JOB 19a is that case.

TiDB's default `tidb_opt_join_reorder_threshold` is 0, so the optimizer's own reorder is greedy and produces a linear tree. `LEADING` is how this search overrides that order. Do not raise the threshold as a substitute for naming the order.

## When to reorder

Propose a `LEADING` child when either:

- **Plan evidence.** In the parent `EXPLAIN`, some join's `estRows` (or `EXPLAIN ANALYZE` `actRows`) drops by an order of magnitude or more, and that join is near the root while the joins below it scan million-row tables. The collapsing predicate belongs on the first pair.
- **Predicate evidence, checked against runtime.** An `IN` list of a few values, an equality to a dimension row (`info_type.info = 'release dates'`), or a selective `LIKE` on a name, against a table of hundreds of thousands or millions of rows. Confirm with `EXPLAIN ANALYZE` or a cheap count when the estimate is already known to be wrong.

Do not reorder on the predicate story alone when actual rows contradict it. JOB 16b and 17e look up `keyword = 'character-name-in-title'`, estimated at about 32 `movie_keyword` rows. `EXPLAIN ANALYZE` on 16b returned **43,721**. The default plan already started at that keyword. Moving it "earlier" is a no-op, and treating it as a tiny anchor is false.

## When the reorder will not remove the slow part

- The selective column has no index, so the first join is still a full scan of the big table. JOB 19d's `cast_info.note` is this case: the reorder helped only **1.39×** (17,967 ms → 12,961 ms).
- A later join is a low-cardinality equality (phonetic codes) whose inputs stay large. JOB-Complex q21 still hash-joins `char_name` at the end; keyword-first helped **2.69×**, not 50×.

Those are still legal children. Drop them if the median does not beat the parent.

## Measured example: JOB 11d

Measured 2026-10-25, client wall clock. Baseline is the median of the last 5 of 8 serial runs. The new plan is one warmup plus three measured runs. Result text matched the default plan's.

Default spine, leaf to root. Every step is HashJoin. `estRows` after the join:

1. `company_type ⋈ movie_companies`, `note IS NOT NULL`, est 2,288,639. `movie_companies` full scan 4,958,296.
2. `company_name`, `country_code != '[pl]'`, full scan 362,131.
3. `title`, `production_year > 1950`, full scan 4,737,029.
4. `movie_link` full scan 2,585,150.
5. `link_type`.
6. `movie_keyword` full scan 7,480,087, est **8,378,863**.
7. `keyword IN ('sequel', 'revenge', 'based-on-novel')` last, est **107**.

The only selective predicate is step 7, and it sits on top of an 8.4M-row intermediate. Three keyword values against 236,627 keyword rows, with an index on `movie_keyword.keyword_id`.

New plan:

```sql
SELECT /*+ LEADING(k, mk, t, ml, mc, cn, ct, lt) */ ...
```

Spine after the hint:

1. `keyword ⋈ movie_keyword` via `keyword_id_movie_keyword`, est **96**.
2. `title` by `movie_id` range scan, then `production_year > 1950`.
3. `movie_link` by `movie_id` index, est 770.
4. `movie_companies` by `movie_id` index, then `note IS NOT NULL`, est 1,737.
5. `company_name`, `company_type`, `link_type`. No later estimate exceeds 1,737.

| | median | min |
|---|---:|---:|
| default (5 measured runs) | 299,066 | 276,202 |
| `LEADING(k, mk, t, ml, mc, cn, ct, lt)` (3 measured runs: 6012, 5912, 5812) | 5,912 | 5,812 |

Speedup 299066 / 5912 = **50.6×**.

The same pattern, same day, on JOB 24a: `keyword IN ('hero', 'martial-arts', 'hand-to-hand-combat')` was the last join (est 7,480,087 → 96) after a 63,475,835-row `cast_info` scan. `LEADING(k, mk, t, mi, it, mc, cn, ci, rt, n, an, chn)` moved that pair first. Median 10,470 ms → 483 ms (**21.7×**), result matched.
