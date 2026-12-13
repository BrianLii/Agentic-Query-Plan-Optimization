# Running the plan search

Prerequisites: TiDB is running with `imdbload` loaded and the smoke test in
[setup.md](setup.md) step 7 passes; `make queries` has been run; `claude` is installed and
logged in (`curl -fsSL https://claude.ai/install.sh | bash`, then `claude` once to log in).

All commands run from the repository root.

## 1. How the search works

The search space is a tree of hint sets for one query.

- **Root `A`**: no hints. This is the optimizer's own plan.
- **Edge**: one rewrite stacked on the parent's hints. A table keeps one join method and one
  build/probe side, and a new `LEADING` replaces the old one.
- **Score**: the median wall-clock time of 3 runs, after 1 warm-up run. Lower is better.

Every rewrite belongs to one of three strategies. Each strategy has a reference file in
`search/reference/` that the agent reads as part of its system prompt:

| Strategy | Allowed hints | Reference |
|---|---|---|
| 1. Physical join method | `INL_JOIN`, `INL_HASH_JOIN`, `HASH_JOIN` | `01-physical-join.md` |
| 2. Hash-join build/probe side | `HASH_JOIN_BUILD`, `HASH_JOIN_PROBE` | `02-hash-build-probe.md` |
| 3. Join reorder | one `LEADING(...)`, optionally with strategy 1/2 hints that fix joins under the new order | `03-join-reorder.md` |

A step of `search/search.py` (epsilon-greedy) does the following:

1. **Select** a node. With probability 0.7 it takes the fastest timed node that still has room
   for children (exploit). Otherwise it picks a random leaf (explore). Selection uses a fixed
   seed per query, so runs can be reproduced.
2. **Expand.** The driver starts a new `claude -p` session that may only use `Read` and `Grep`.
   The session gets the query, the root's and the node's `EXPLAIN ANALYZE`, the children
   already tried and a small leaderboard. It answers with structured output: either one child
   (strategy, hint, trigger) or `exhausted`.
3. **Validate.** The driver runs `EXPLAIN` on the stacked hint. It rejects the child if TiDB
   warns about the hint, if the plan is identical to an existing node, or if the child breaks
   a strategy rule. A rejected child goes back to the same session (`--resume`) with the reason,
   up to 3 retries. If the agent declares `exhausted` but one of the candidates it named passes
   `EXPLAIN`, the driver asks it to try that candidate instead.
4. **Evaluate.** The driver times the child serially. A run slower than 5 times the best
   median (and at least 2 s) is stopped and marked `too_slow`. A child whose result differs
   from the root's is marked `mismatch`.

The search stops after `B` timed children, after the per-query time cap, or when no node can
be expanded. The beam search (`search/beamsearch.py`) uses the same expansion, validation and
timing steps. It differs only in which nodes get expanded. Each round expands every node in the
beam twice, in order of median, and the next beam is the 2 fastest children of the round
(k = 2, f0 = f = 2).

| Parameter | Value | Where |
|---|---|---|
| epsilon (explore probability) | 0.3 | `search.py` constant `EPSILON` |
| max children of the root / of other nodes | 5 / 3 | `ROOT_CHILD_CAP`, `CHILD_CAP` |
| leaderboard size | 2 | `LEADERBOARD` |
| retries after a rejection | 3 | `MAX_RETRIES` |
| timing | 1 warm-up + 3 runs, median | `WARMUPS`, `RUNS` |
| too_slow cutoff | 5x the best median, at least 2 s | `SLOW_FACTOR`, `SLOW_FLOOR_MS` |
| beam width / fan-out | k = 2, f0 = 2, f = 2 | `beamsearch.py` constants `K`, `F0`, `F` |
| budget B, time cap | 8 children, 15 min | command-line options (below) |

## 2. Run a suite

```bash
make job                                         # JOB, 113 queries
make job-complex                                 # JOB-Complex, 30 queries
make all                                         # both, JOB first
make job ARGS="--budget 12 --model opus"         # extra options go in ARGS
make all ARGS=--dry-run                          # show what would run and what is skipped

make beam-job / beam-job-complex / beam-all      # the same suites with beam search
```

A full suite takes hours, so run it inside `tmux` or `screen`. Use the driver directly to run
a subset of queries:

```bash
python3 search/search.py run 1a                  # one query
python3 search/search.py run 6a..9d q01..q05     # ranges, in JOB order
python3 search/beamsearch.py run 11d q24         # beam search, same syntax
```

| Option | Default | Meaning |
|---|---|---|
| `--budget B` | 8 | maximum number of timed children per query |
| `--time-cap-min M` | 15 | per-query wall-clock cap in minutes, checked before each step (`inf` = no cap) |
| `--seed S` | 0 | selection seed; each query uses `S:<query>` (`search.py` only) |
| `--model X` | `$PLANSEARCH_MODEL`, else `sonnet` | model alias or id passed to `claude --model` |
| `--effort E` | `$PLANSEARCH_EFFORT`, else `medium` | `low`, `medium`, `high`, `xhigh` or `max` |
| `--dry-run` | off | list the queries to run and skip, then exit |

Environment variables, read by `benchmark/scripts/tidb.py`:

| Variable | Default | Meaning |
|---|---|---|
| `PLANSEARCH_DB` | `imdbload` | database to run on |
| `PLANSEARCH_OUT` | `ongoing-search/` or `ongoing-search-beam/` | output directory |
| `PLANSEARCH_MAX_EXEC_MS` | 590000 | per-statement cap in ms |
| `PLANSEARCH_MEM_QUOTA` | server setting | per-session `tidb_mem_quota_query` in bytes |

## 3. Rules for valid timings

- **Only one query may run on the database at a time.** The two drivers share a lock file
  (`.search.lock`), so two searches cannot overlap. Do not run other SQL against TiDB while a
  search is running.
- A query directory with `result.json` counts as finished and is skipped. Rerunning the same
  command therefore resumes a batch where it stopped.
- A query directory without `result.json` is a partial run. It is moved to
  `<suite>/.incomplete/` and the query is rerun from scratch, because continuing a partial
  search would make its time and token counts incomparable.
- If `claude -p` fails or times out, that query is marked failed and moved to `.incomplete/`,
  and the batch goes on with the next query.

## 4. Output

```text
ongoing-search/                     # ongoing-search-beam/ for the beam search
├── summary.md                      # written by `make report` / `make beam-report`
├── logs/                           # console logs of make runs
└── <suite>/                        # job or job-complex
    ├── <query>/
    │   ├── result.json             # full record: nodes, steps, tokens, times; written atomically at the end
    │   ├── report.md               # readable log of the search
    │   ├── state.json              # updated after every step (progress)
    │   ├── <node>.explain.txt      # EXPLAIN of every node
    │   ├── <node>.analyze.txt      # EXPLAIN ANALYZE of every timed node
    │   ├── A.result.txt            # the root's query result (used to check children)
    │   └── step-<k>.agent.jsonl    # prompt and raw output of every claude call in step k
    └── .incomplete/                # partial or failed runs
```

`result.json` fields that matter most:

- `winner`: the fastest node, with its `hint`, `median` (ms), `speedup` against the root, and
  `found_by` (`root`, `exploit` or `explore`) or, for beam search, its `depth` and `round`.
- `root_median`: the median of the optimizer's plan.
- `time`: `wall_s`, `agent_s` and `db_s`.
- `tokens`: token counts and `cost_usd` summed over all `claude` calls.
- `nodes`, `steps` and `rejected`: the full tree and every proposal.

## 5. Summarize

```bash
make report          # python3 search/search.py report
make beam-report     # python3 search/beamsearch.py report
```

Each summary shows the speedup distribution (median, geometric mean, buckets), total wall,
agent and database time, total tokens and cost, and one row per query. Reports only read
`result.json` files, so they are safe to run during a search.

To apply a winning hint by hand, put it after `SELECT`:

```sql
SELECT /*+ LEADING(k, mk, t, ci, n) INL_JOIN(ci) */ MIN(...) FROM ...
```
