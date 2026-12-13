# Agentic Plan Search on TiDB

This is the code for our experiments on finding faster TiDB plans with an LLM agent. We
start from the plan the optimizer picks, then let an agent (Claude Code, run as `claude -p`)
propose optimizer hints one rewrite at a time. Each candidate plan is timed on the real
database, and the fastest one is kept. The workloads are the Join Order Benchmark
(JOB, 113 queries) and JOB-Complex (30 queries) on the IMDb dataset, running on TiDB v8.5.3.

Two search drivers share the same agent, validation and timing code:

- `search/search.py` runs an epsilon-greedy tree search (the main method).
- `search/beamsearch.py` runs a beam search over the same tree (for comparison).

`scaling-up-dataset/` has the scripts that scale IMDb up with Dscaler (2x, 5x, 7x)
and rerun the search on the larger databases. It has its own
[README](scaling-up-dataset/README.md).

## Repository layout

```text
.
├── Makefile                  # make imdb / queries / job / job-complex / all / report / beam-*
├── requirements.txt          # Python deps for the IMDb -> CSV converter
├── benchmark/
│   ├── tidb-compose.yml      # single-node TiDB v8.5.3 cluster (PD + TiKV + TiDB)
│   ├── tidb-schema.sql       # JOB schema (database imdbload)
│   ├── tidb-indexes.sql      # 23 secondary indexes
│   └── scripts/
│       ├── prepare_imdb.py   # IMDb plain-text files -> JOB CSVs
│       ├── load_tidb.sh      # CSVs -> TiDB (schema, data, indexes, ANALYZE)
│       └── tidb.py           # helpers: query files, hint stacking, mysql, EXPLAIN, compact plans
├── search/
│   ├── search.py             # epsilon-greedy tree search driver
│   ├── beamsearch.py         # beam search driver (reuses search.py)
│   └── reference/            # the three strategy references, put into the agent's system prompt
├── docs/
│   ├── setup.md              # download, preprocess, start TiDB, load the data
│   └── experiments.md        # run the searches, options, output format
└── scaling-up-dataset/       # Dscaler pipeline and scaled-DB experiments (separate README)
```

## Requirements

- Linux with Docker Engine and the `docker compose` plugin.
- About 60 GB of free disk for the 1x database: the CSVs take about 15.5 GB and TiKV data about 14 GB, plus the raw files.
- A `mysql` command-line client, `python3` (3.12 for the data converter), `wget` and `git`.
- [Claude Code](https://docs.claude.com/en/docs/claude-code) (`claude`) installed and logged in. The search calls `claude -p`.

## Quick start

All commands run from this directory.

```bash
# 1. Query files: clones the two benchmark repos into vendor/ and writes JOB/ and JOB-Complex/
make queries

# 2. Download the IMDb snapshot into imdb/
make imdb

# 3. Convert it to CSV (Python 3.12 venv)
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python benchmark/scripts/prepare_imdb.py --data-dir imdb --output-dir benchmark/generated

# 4. Start TiDB, relax the limits, load the data into database imdbload
sudo docker compose -f benchmark/tidb-compose.yml up -d
mysql -h 127.0.0.1 -P 4000 -u root -e "
  SET GLOBAL tidb_mem_quota_query = 0;
  SET GLOBAL max_execution_time = 0;
  SET GLOBAL tidb_gc_life_time = '24h';"
DATA_DIR=benchmark/generated bash benchmark/scripts/load_tidb.sh

# 5. Run the search
make job-complex                  # 30 JOB-Complex queries
make job                          # 113 JOB queries
make report                       # summary -> ongoing-search/summary.md
```

Each step has more detail, including disk placement, troubleshooting and the full list of
options, in these guides:

1. [docs/setup.md](docs/setup.md): install Docker, download and preprocess IMDb, start TiDB, load and check the data.
2. [docs/experiments.md](docs/experiments.md): run the epsilon-greedy and beam searches, choose models and budgets, and read the output.
3. [scaling-up-dataset/README.md](scaling-up-dataset/README.md): build the scaled databases and run the search on them.

## Note on the dataset

The JOB paper uses a 2013 IMDb snapshot. The files we download are a later (2017-era)
snapshot from the same mirror, so absolute runtimes and some query results differ from
the paper. All comparisons in our experiments are made on the same local database.
