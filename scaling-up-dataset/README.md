# Scaling IMDb up with Dscaler

These scripts build larger copies of the JOB database with
[Dscaler](https://github.com/jayCool/DscalerSource) (Zhang and Tay, "Dscaler: Synthetically
Scaling A Given Relational Database", VLDB 2016). They load the copies into the same TiDB
cluster, time the default plans and rerun the plan search on them.

```text
imdbload (1x) --Dscaler--> imdb_x2o, imdb_x5o, imdb_x7o
```

The `o` suffix marks the *original layout*: row ids are renumbered to follow `imdbload`'s
physical order (see [Physical layout](#physical-layout)). The databases without the suffix
(`imdb_x2`, ...) keep Dscaler's own row order.

Prerequisites: the main setup is done ([../docs/setup.md](../docs/setup.md)), so TiDB is running
with `imdbload` loaded and `make queries` has been run. You also need:

- JDK 17 (`sudo apt-get install -y openjdk-17-jdk-headless`).
- The Docker images `pingcap/tidb-lightning:v8.5.3` (loading) and `pingcap/br:v8.5.3` (backup and restore only).
- A large machine. At 7x, Dscaler peaks at about 70 GB RSS, TiKV uses 130–160 GB of memory
  during the experiments, and the 7x database is about 160 GB of KV data.
- Several hundred GB of local disk for the work directory.

All commands run from the repository root.

```bash
S=scaling-up-dataset/scripts
export DSCALER_WORK=/data/$USER/dscaler       # large local disk; holds inputs, outputs and CSVs
```

## 1. Build Dscaler

```bash
bash scaling-up-dataset/setup_dscaler_fixed.sh
```

This clones upstream Dscaler into `scaling-up-dataset/DscalerSource/` (commit `2d9d78f`). It
creates `scaling-up-dataset/DscalerFixed/` as a git worktree with `dscaler-scale-fixes.patch`
applied, then builds `DscalerFixed/dist-fixed/Dscaler.jar`. The patch does not change the
algorithm:

1. **Thread race fix.** Upstream runs one thread per referencing table, and those threads
   share an unsynchronized `HashMap` cache in CommonLibs `DB.getReferencingTables()`.
   Concurrent writes can drop entries, so a table's output file ends up empty while the
   process still exits with 0. The patch vendors CommonLibs and makes that method
   `synchronized`.
2. **Overflow guards.** Sums that grow with table size (`EdgeAdjust.product`,
   `NodeAdjustment.sumVector`, `ParaCompAvaStats`) are computed as `long` with
   `Math.toIntExact` / `multiplyExact` / `addExact`. A real overflow fails loudly instead of
   producing wrong data.
3. **Faster 2-FK writer.** `printTableForTwoKeys` walks only the indexes it will output instead
   of scanning the whole joint-degree group for every entry. The output is identical, and peak
   memory at 5x drops from 87 GB to 68 GB.
4. **`build.sh`.** Compiles with plain `javac`; NetBeans is not needed.

## 2. Pipeline

```bash
# Key structure of imdbload -> Dscaler input (~2 min)
bash $S/export_dscaler_input.sh $DSCALER_WORK/imdb_in_split

# Original non-key columns, keyed by row id (~10 min)
bash $S/export_originals.sh $DSCALER_WORK/orig

# Run Dscaler (7x: ~17 min). Heap defaults to -Xmx220g; set DSCALER_XMX to change it.
JAR=scaling-up-dataset/DscalerFixed/dist-fixed/Dscaler.jar
mkdir -p $DSCALER_WORK/logs
bash $S/run_dscaler.sh $JAR $DSCALER_WORK/imdb_in_split $DSCALER_WORK/out_x7 7 $DSCALER_WORK/logs/x7
grep exit= $DSCALER_WORK/logs/x7.err                  # exit=0

# Check: every table has exactly 7x the rows, every FK in range. All lines must end in OK.
bash $S/check_dscaler_output.sh $DSCALER_WORK/imdb_in_split $DSCALER_WORK/out_x7 7

# Materialize CSVs -> create empty schema -> tidb-lightning -> ANALYZE -> row-count check
bash $S/build_scaled_db.sh $DSCALER_WORK/out_x7 imdb_x7o
```

Repeat the last four commands with `2` / `imdb_x2o` and `5` / `imdb_x5o`. Dscaler is not
seeded, so every run produces a different (equally valid) database.

`build_scaled_db.sh` options (environment variables):

| Variable | Meaning |
|---|---|
| `LAYOUT=original` (default) / `dscaler` | row-id order; name the database without `o` for `dscaler` |
| `MATERIALIZE_ONLY=1` | only write the CSVs |
| `REUSE_CSV=1` | load CSVs written by an earlier `MATERIALIZE_ONLY=1` run |
| `ORIG_DIR`, `SRC_DB` | non-key dump (default `$DSCALER_WORK/orig`), source DB (default `imdbload`) |

`finalize_scaled_db.sh DB` reruns only the post-load steps (`ANALYZE`, row counts).

## 3. How the JOB schema is given to Dscaler

Dscaler only models keys. It preserves PK/FK degree correlations (joint degrees and
referencing vectors), and every synthetic tuple copies its non-key values from the original
tuple with the closest key pattern. Its input format requires every key to be a dense,
0-based integer with no NULL or dangling FKs, and it splits non-key text on whitespace. We
therefore model the schema as follows:

- **Non-keys are a single token: the original row id.** `materialize.py` uses it to copy all
  non-key columns back from `imdbload`.
- **Key tables.** `title`, `name`, `char_name`, `company_name` and `keyword` are referenced
  tables. The 10 fact tables reference them through `movie_id`, `person_id`, `company_id`,
  `keyword_id`, `linked_movie_id` and `person_role_id`.
- **Dimension FKs are non-keys.** `kind_id`, `info_type_id`, `role_id` and similar columns
  are copied with their tuple, and the 6 dimension tables are copied unchanged. Scaling
  them would change the meaning of predicates such as `it.info = 'rating'`.
- **`cast_info` is split** into `cast_info_r` (with `person_role_id`) and `cast_info_n`
  (`person_role_id` is NULL, 54% of rows), and the two are merged again after scaling. A
  single NULL-sentinel `char_name` row would have a degree of 34 million, which makes
  Dscaler's `EdgeAdjust` run forever.
- `title` has one id gap and is mapped to dense indexes. 10 `aka_title` rows and 268
  `movie_link` rows with dangling `title` references are dropped. Output keys are 1-based.

## 4. Loading

Ordinary TiDB writes (`LOAD DATA`, `INSERT ... SELECT`) reach only 20–50k rows/s on one TiKV,
so the scaled data is loaded with **tidb-lightning in physical mode**. `materialize.py` writes
the final CSVs, and `run_lightning.sh` runs lightning in a container on the compose network.
Lightning ingests the sorted KV pairs, including the 23 indexes, straight into TiKV and
checksums every table. `materialize.py` runs its large passes in parallel (`--key-workers`,
`--write-workers`) and caches the original non-key values under `orig/cache/`. Delete that
cache after rerunning `export_originals.sh`.

If the host starts swapping during `materialize.py` (TiKV itself uses a lot of memory),
`sudo swapoff -a && sudo swapon -a` brings the throughput back.

## 5. Things that change runtimes on scaled data

### Physical layout

A TiDB row id is the physical order of rows in TiKV. `imdbload` is clustered by the IMDb
import order. For example, `movie_info` is clustered by `info_type_id` and `cast_info` by
`role_id` and then `person_id`. Dscaler's PK order destroys this clustering, so index range
scans turn into random reads. With the same plan and twice the rows, JOB `1a` went from
0.9 s to 13.9 s.

`materialize.py --layout original` (the default) renumbers every table to match `imdbload`'s
order (`SORT_SPEC`) and remaps all FKs. This is only a permutation of ids: degree histograms,
value distributions and query answers are unchanged. `1a` on 2x drops back to 2.3 s.

### Statistics on predicate columns

TiDB v8.5 defaults to `tidb_analyze_column_options = PREDICATE`. `ANALYZE` then collects
column statistics only for indexed columns and for columns that have already appeared in a
query predicate. A freshly loaded database has never seen a query, so its `ANALYZE` covers
only the id and FK columns. Predicate columns such as `production_year`, `info` and `note`
get default selectivities. `imdbload`, which has been queried, has their histograms. To
compare with full statistics, run `ANALYZE TABLE t ALL COLUMNS` on the scaled database.
Doing so changes the plans, so the backups below keep the statistics as they were.

### Plan changes

On the scaled databases, the optimizer picks different plans for some queries (8b, 24b, 7a,
32a, q07). To measure the data growth alone, run every query with its 1x plan pinned:

```bash
bash $S/run_all_timing.sh imdbload                      # 1x default plans -> results/imdbload.jsonl
python3 $S/extract_plan_hints.py --db imdbload          # run soon after: statement summary keeps ~12 h
PIN=1 bash $S/run_all_timing.sh imdb_x2o imdb_x5o imdb_x7o   # -> results/<db>.pinned.jsonl
```

## 6. Timing the default plans

```bash
bash $S/run_all_timing.sh imdbload imdb_x2o imdb_x5o imdb_x7o    # -> scaling-up-dataset/results/<db>.jsonl
python3 $S/analyze_results.py --dbs imdb_x2o,imdb_x5o,imdb_x7o   # -> results/summary.md
```

`run_queries.py` runs 1 warm-up run and then 3 timed runs (only 1 timed run if the warm-up took
more than 30 s), with a 1-hour cap per statement. It appends one JSON line per query and skips
queries that are already in the file, so an interrupted run resumes. `run_all_timing.sh`
refuses to start while Dscaler, materialize, lightning or a search is running.

## 7. Plan search on a scaled database

The search drivers take the database and output directory from environment variables (see
[../docs/experiments.md](../docs/experiments.md)). **Always set `PLANSEARCH_OUT`.** Otherwise the
scaled results land in the 1x output directory, and queries already finished at 1x are
skipped.

`run_scaled_search.sh` uses the settings of our 7x experiment: beam search,
`claude-haiku-5-5`, budget 8, no time cap, a 1-hour statement cap and an 80 GiB session
memory quota. It also turns off spilling to disk during the run:

```bash
bash $S/run_scaled_search.sh imdb_x7o ongoing-search-beam-x7o \
  11d 19d 11c 16b 24a 19c 9d 8c 19a q19 19b q08 q21 13d q27 17f q30 31c 17b 25c 4c 9c 17c 22d 9a 30b 31a 17d 30a
```

These are the 30 queries with the longest 1x default-plan runtimes, except `q24`. That
query's default plan exceeds 80 GiB at 7x and cannot be searched. `MODEL`, `EFFORT` and
`BUDGET` override the defaults.

Compare with a 1x beam search over the same queries (run with `--time-cap-min inf`):

```bash
python3 $S/compare_scaled_search.py ongoing-search-beam ongoing-search-beam-x7o 7
```

For each query, the table gives the 1x and 7x default-plan (A) and winner (W) medians, the
speedups, and whether the 7x winner beats the linearly scaled 1x default plan.

## 8. Backup and restore

Dscaler is not deterministic, so to repeat an experiment on another server you move the
loaded database and its exact optimizer statistics. Rerunning Dscaler would give a different
database. Backups use BR v8.5.3. BR does not save statistics, so the scripts dump them as JSON
from the TiDB status port and restore them with `LOAD STATS`.

```bash
# Backup: one directory per DB, plus cluster-env/ (non-default globals, config,
# image digests, EXPLAIN of all 143 queries) and SHA256SUMS
DEST=/data/$USER/br_backup bash $S/br_backup.sh imdb_x7o

# Restore on a new server (same compose file, DB must not exist yet)
cd /path/to/br_backup && sha256sum -c SHA256SUMS && cd -
bash $S/br_restore.sh /path/to/br_backup imdb_x7o
```

`br_restore.sh` applies the original server's non-default global variables (skip with
`APPLY_GLOBALS=0`). It turns off auto-analyze until the saved statistics are loaded, copies the
backup into the TiKV volume and runs `br restore db`, which verifies every table's checksum.
It then loads the statistics and compares `COUNT(*)` with the saved row counts. The TiKV
volume needs room for the backup plus the restored data (7x: about 26 GB + 33 GB). Set
`TIKV_VOLUME` and `DOCKER_NETWORK` if your compose project is not named `benchmark`.

Check that the optimizer sees the same thing as on the original server:

```bash
python3 $S/dump_explain.py --db imdb_x7o --out /tmp/explain_x7o
python3 $S/dump_explain.py --compare /path/to/br_backup/cluster-env/explain_imdb_x7o /tmp/explain_x7o
```

Expect at least 141 of the 143 plans to be identical. 33a and 33c contain two symmetric aliases
with equal cost, so the chosen side can change even between two runs on the same server. To
reproduce the 7x experiment, do not run `ANALYZE` on the restored database.

## Scripts

| Script | Purpose |
|---|---|
| `export_dscaler_input.sh OUT` | `imdbload` key structure → Dscaler input + `config.txt` |
| `export_originals.sh OUT` | non-key columns of every scaled table, keyed by original id |
| `run_dscaler.sh JAR IN OUT SCALE [LOG]` | run Dscaler, log to `LOG.out` / `LOG.err` |
| `check_dscaler_output.sh IN OUT SCALE` | row counts and FK ranges of a Dscaler output |
| `materialize.py` | Dscaler output + original non-keys → lightning CSVs (called by `build_scaled_db.sh`) |
| `build_scaled_db.sh OUT DB` | materialize, create schema, lightning, finalize |
| `run_lightning.sh WORK`, `lightning.toml.in` | tidb-lightning physical import |
| `finalize_scaled_db.sh DB` | `ANALYZE` and row-count checks |
| `run_queries.py`, `run_all_timing.sh` | time default (or pinned) plans |
| `extract_plan_hints.py` | 1x plans as TiDB plan hints, for pinned timing |
| `analyze_results.py` | runtime ratios of scaled vs 1x default plans |
| `run_scaled_search.sh DB OUT QUERY...` | beam search on a scaled DB |
| `compare_scaled_search.py BASE SCALED SCALE` | 1x vs scaled search results |
| `br_backup.sh`, `br_restore.sh`, `dump_explain.py` | move a scaled DB with its statistics to another server |
