# Strategy 2 — Swap hash-join build and probe

The operator stays HashJoin. Only which child is built into the hash table changes. The build side is materialized in memory. A build side that is many times larger than the probe side wastes that memory and that scan when the probe input is already the smaller filtered stream.

Hint: `HASH_JOIN_PROBE(t)` makes `t` the probe side (so the other child is built). `HASH_JOIN_BUILD(t)` makes `t` the build side. Use the table that is currently on the wrong side. Join order and the HashJoin-versus-IndexJoin choice stay put. If several HashJoins in one plan are all build-heavy and each is on the critical path, one child may list several tables, as `q15` did. Prefer one join per child when only one of them is slow.

## When to swap

Swap when `EXPLAIN ANALYZE` shows all of:

- The join is a HashJoin, not an IndexJoin. On IndexJoin, "Build" means the outer driver, not a hash table. Do not apply this strategy there.
- Actual build rows are at least 10,000 and several times the actual probe rows.
- The build side's scan or build time is on the critical path. A large build that the parent is already waiting on for a slower child will not get faster if you flip it.

`estRows` is the wrong signal. Use `actRows` on the `(Build)` and `(Probe)` children.

## When not to swap

Flipping a build-heavy HashJoin that is not the slow operator does nothing. On 2026-09-28 the same flip was applied to five JOB-Complex queries. Four of them had a HashJoin with actual build above 10,000 and well above the probe, and the median did not move:

| Query | build rows | probe rows | before median | after median | speedup |
|---|---:|---:|---:|---:|---:|
| q08 | 2,067,048 | 14 | 3140 ms | 3160 ms | 0.99× |
| q10 | 339,227 | 627 | 2160 ms | 2130 ms | 1.01× |
| q19 | 2,673,058 | 39,202 | 2970 ms | 3010 ms | 0.99× |
| q21 | 2,598,193 | 39,202 | 2970 ms | 3000 ms | 0.99× |

Those builds were not the critical path. The hash join was waiting on the slower child. A child that only flips such a join should be dropped after one measurement, not expanded further.

## Measured example: JOB-Complex q15

Measured 2026-09-28, client wall clock, median of 5 (that runner had no warmup). Corroborating `EXPLAIN ANALYZE` medians: 2320 ms → 1010 ms.

Default plan, three HashJoins whose actual build side was the larger one:

| Join input moved to probe | build rows (before) | probe rows (before) |
|---|---:|---:|
| `movie_keyword` | 7,480,087 | 390,842 |
| `keyword` | 236,577 | 16,503 |
| `company_name` | 138,914 | 52,848 |

The page-5 diagram in the progress report is the first of these: build the 7.48M-row `movie_keyword` scan, probe the 390.8K-row side, 2365 ms.

New plan, still all HashJoins, same join order:

```sql
SELECT /*+ HASH_JOIN_PROBE(mk, k, cn) */ ...
```

After the flip, none of those HashJoins still had a build side above 10,000 rows that was larger than its probe.

| | run 1 | run 2 | run 3 | run 4 | run 5 | median | min |
|---|---:|---:|---:|---:|---:|---:|---:|
| before | 2376 | 2368 | 2252 | 2365 | 2274 | 2365 | 2252 |
| after | 993 | 980 | 992 | 974 | 937 | 980 | 937 |

Speedup 2365 / 980 = **2.41×**. The result matched the unbound plan. The hint was pinned with `CREATE GLOBAL BINDING` in that experiment; do not pin unless the user asks.
