# Strategy 1 — Same logical join, hash join or index join

The logical operator stays an equijoin. The physical operator is either HashJoin (build a hash table on one side, scan the other) or IndexJoin / IndexHashJoin (drive from the outer side and look up an index on the inner side).

Hints: `HASH_JOIN(t1)` forces hash join when `t1` is the inner table. `INL_JOIN(t1)` or `INL_HASH_JOIN(t1)` forces index join with `t1` inner. Join order stays put. If the hint does not change that operator, discard the child.

## When to switch HashJoin to IndexJoin

Switch when `EXPLAIN ANALYZE` shows all of:

- The side that would drive the index join has a small actual cardinality (thousands of rows, not millions).
- The other side is a large table, and the join key is indexed (primary key or one of the secondary indexes in `benchmark/tidb-indexes.sql`).
- HashJoin time is spent scanning or building that large table.

Do not switch on the estimate alone. In 10a the estimate said `cast_info` was millions of rows; the `LIKE` filters made the true outer side small, which is why the hash table was the wrong structure.

## When to switch IndexJoin to HashJoin

Switch when `EXPLAIN ANALYZE` shows all of:

- An `IndexLookUp` returns hundreds of thousands of actual rows, or more, and that is far above `estRows`.
- The inner table is not larger than that lookup by a big factor, so one sequential scan plus a hash table can replace the random point reads.
- `TableRowIDScan` or the index task accounts for a large share of operator time (many cop tasks, high KV read time).

A tiny `estRows` on an IndexJoin is not evidence to keep it. 16b's estimate said the `aka_name` lookup returned 1,684 rows.

## Measured example: HashJoin to IndexJoin (JOB 10a)

Measured 2026-09-28, TiDB v8.5.3, client wall clock, warmup 1, median of 5.

The default plan hashed `movie_companies` (4.96M rows) and `char_name` (4.31M rows) above the filtered `cast_info` side. Runtime feedback from the surrounding 10-series: the `LIKE` on `cast_info.note` leaves a small outer (10b's analyze saw 39 qualifying `cast_info` rows), so the hash builds were scanning tables the index could probe.

New plan, join order unchanged:

```sql
SELECT /*+ INL_JOIN(mc, chn, t) */ ...
```

`movie_companies`, `char_name`, and `title` became IndexJoin. The slide on page 5 of the progress report records the post-change lookups at 26.7K rows (`movie_companies`) and 3.7K rows (`char_name`).

| | run 1 | run 2 | run 3 | run 4 | run 5 | median | min |
|---|---:|---:|---:|---:|---:|---:|---:|
| before | 2444 | 1902 | 1935 | 1975 | 1952 | 1952 | 1902 |
| after | 982 | 977 | 1191 | 1146 | 1193 | 1146 | 977 |

Speedup 1952 / 1146 = **1.70×**. Result checksum matched.

The same hint on 10b, whose result is empty on this 2017 snapshot, went from median 1635 ms to 846 ms (**1.93×**). Swapping only one HashJoin's build and probe on 10b did not help; the index-join rewrite is what did.

## Measured example: IndexJoin to HashJoin (JOB 16b)

Measured 2026-10-25. Default median of the last 5 of 8 runs: 10470 ms (runs 10476, 10495, 10470, 10403, 10398).

`EXPLAIN ANALYZE` of the default plan (one run, 11 s, consistent with that median):

- The plan is an IndexJoin spine starting at `keyword = 'character-name-in-title'`.
- Final IndexJoin estimated 1,684 rows and returned **5,245,106**.
- `aka_name` lookup estimated 1,684 and returned **879,651**. The index task alone reported 33.4 s of work (overlapped under the 11 s wall). `aka_name` itself has 1,312,273 rows.

That is the trigger: the index lookup is larger than a scan of the inner table. Child hint, order unchanged:

```sql
SELECT /*+ HASH_JOIN(an) */ ...
```

`cast_info` stayed IndexHashJoin. `aka_name` became a HashJoin probe via `TableFullScan` of 1,312,273 rows. `HASH_JOIN(an, ci)` is a different, rejected child: it also full-scans `cast_info` (63,475,835 rows).

Timed 2026-10-25, one warmup plus three measured runs, result text identical to the default plan's:

| | warmup | run 1 | run 2 | run 3 | median | min |
|---|---:|---:|---:|---:|---:|---:|
| `HASH_JOIN(an)` | 6620 | 5838 | 6064 | 5963 | 5963 | 5838 |

Speedup 10470 / 5963 = **1.76×**.
