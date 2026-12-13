# Setup: data, TiDB and the `imdbload` database

This guide takes a fresh Linux machine to a running TiDB v8.5.3 with the JOB database
`imdbload` loaded, indexed and analyzed. Our runs used Ubuntu 22.04 on CloudLab. A full
load from the raw files takes about 3 hours.

All commands run from the repository root (the directory that holds the `Makefile`) unless
a step says otherwise.

## 0. Disk layout

Put the large files on a local disk with a few hundred GB free, not on NFS. The large files
are Docker's data directory (the TiKV volume), the IMDb files and the CSVs. Below, that disk
is mounted at `/data`; change the path to match your machine.

```bash
sudo mkdir -p /data/$USER && sudo chown $USER: /data/$USER
```

> On CloudLab the root partition is only 64 GB. Create the extra local filesystem first:
> `sudo mkdir /mydata && sudo /usr/local/etc/emulab/mkextrafs.pl /mydata` (add `-f` if it
> complains about a non-zero partition type), and use `/mydata` instead of `/data`.

## 1. Install Docker and the MySQL client

Install `docker-ce` from Docker's own apt repository
(<https://docs.docker.com/engine/install/ubuntu/>), not Ubuntu's `docker.io` package.
Set Docker's `data-root` to the large disk before Docker starts for the first time:

```bash
sudo mkdir -p /etc/docker
echo '{ "data-root": "/data/docker" }' | sudo tee /etc/docker/daemon.json

sudo apt-get update
sudo apt-get install -y ca-certificates curl
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
sudo tee /etc/apt/sources.list.d/docker.sources <<EOF
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: $(. /etc/os-release && echo "${UBUNTU_CODENAME:-$VERSION_CODENAME}")
Components: stable
Signed-By: /etc/apt/keyrings/docker.asc
EOF
sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin \
  docker-compose-plugin mysql-client

sudo systemctl enable --now docker
sudo docker info 2>/dev/null | grep 'Docker Root Dir'    # expect /data/docker
```

If Docker was already running before you wrote `daemon.json`, restart it with
`sudo systemctl restart docker`.

## 2. Get the query files

```bash
make queries
```

This clones [join-order-benchmark](https://github.com/gregrahn/join-order-benchmark) and
[JOB-Complex](https://github.com/DataManagementLab/JOB-Complex) into `vendor/` at the commits
we used. It then writes `JOB/` (113 files such as `1a.sql`) and `JOB-Complex/` (30 files,
`q01.sql` to `q30.sql`).

## 3. Download IMDb

The JOB data comes from the IMDb plain-text dumps (`*.list.gz`) on the FU Berlin mirror:

```bash
mkdir -p /data/$USER/imdb
ln -s /data/$USER/imdb imdb
make imdb                      # wget ftp://ftp.fu-berlin.de/misc/movies/database/frozendata/*gz
```

## 4. Preprocess: IMDb files to CSV

The converter uses Cinemagoer's `imdbpy2sql.py`. Cinemagoer 2022.12.27 needs SQLAlchemy 1.4
and breaks on Python 3.14, so use Python 3.12:

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt

.venv/bin/python benchmark/scripts/prepare_imdb.py \
  --data-dir imdb --output-dir /data/$USER/job-generated
```

| Option | Default | Meaning |
|---|---|---|
| `--data-dir` | `imdb/` | directory with the `*.list.gz` files |
| `--output-dir` | `benchmark/generated/` | where `csv/`, `imdb.sqlite`, `static-data.sql` and `manifest.json` go |
| `--force` | off | overwrite a non-empty output directory |

The CSVs take about 15.5 GB. Keep the output directory on a local disk, because SQLite on NFS
is unreliable. If `imdbpy2sql.py` is not found, point to it with
`IMDBPY2SQL=/path/to/imdbpy2sql.py`.

> On some images `python3 -m venv` fails because `ensurepip` is missing. Create the venv with
> `--without-pip`, then install pip with `curl -sS https://bootstrap.pypa.io/get-pip.py | .venv/bin/python`.

## 5. Start TiDB

`benchmark/tidb-compose.yml` starts one PD, one TiKV and one TiDB (all v8.5.3). The data is
kept in the Docker volumes `benchmark_job-pd-data` and `benchmark_job-tikv-data`. TiDB listens
on port 4000 (MySQL protocol) and 10080 (status).

```bash
sudo docker compose -f benchmark/tidb-compose.yml up -d
```

TiKV needs a few tens of seconds to register with PD. Wait until this works:

```bash
mysql -h 127.0.0.1 -P 4000 -u root -e 'SELECT tidb_version()\G'
```

Then set the global limits. The default 1 GB per-query memory quota makes the `cast_info`
load and some queries fail, and the default 10-minute GC lifetime aborts long transactions:

```bash
mysql -h 127.0.0.1 -P 4000 -u root -e "
  SET GLOBAL tidb_mem_quota_query = 0;
  SET GLOBAL max_execution_time = 0;
  SET GLOBAL tidb_gc_life_time = '24h';"
```

Use `stop` and `start` to stop and restart the cluster. **Do not run `down -v`**: it deletes
the volumes, and with them the loaded data.

## 6. Load the data

```bash
DATA_DIR=/data/$USER/job-generated bash benchmark/scripts/load_tidb.sh
```

> This script drops and recreates every table in `imdbload`.

It runs these steps in order:

1. Creates the tables (`tidb-schema.sql`).
2. Loads the static dimension tables and the CSVs.
3. Creates the 23 secondary indexes (`tidb-indexes.sql`).
4. Writes the row counts to `benchmark/results/load-row-counts.tsv`.
5. Runs `ANALYZE TABLE` on every table.

| Variable | Meaning |
|---|---|
| `DATA_DIR` | output directory of `prepare_imdb.py` |
| `TIDB_HOST` / `TIDB_PORT` / `TIDB_USER` / `TIDB_PASSWORD` | connection (default `127.0.0.1:4000`, user `root`, no password) |
| `MYSQL_CLI` | mysql client binary (default `mysql`) |
| `LOAD_CHUNK_TABLE` / `LOAD_CHUNK_LINES` | load one large table in several transactions, e.g. `cast_info` and `1000000` |

The database name `imdbload` is fixed in `tidb-schema.sql` and `tidb-indexes.sql`, and the search
code expects it. If a load is interrupted, check the global settings from step 5 and run the
script again. It always starts from empty tables. If `cast_info` keeps failing, load it in chunks:
`LOAD_CHUNK_TABLE=cast_info LOAD_CHUNK_LINES=1000000`.

## 7. Check the setup

```bash
mysql -h 127.0.0.1 -P 4000 -u root imdbload -e 'SELECT COUNT(*) FROM cast_info;'   # 63475835
mysql -h 127.0.0.1 -P 4000 -u root -e "
  SHOW GLOBAL VARIABLES WHERE Variable_name IN
  ('tidb_mem_quota_query','max_execution_time','tidb_gc_life_time','tidb_server_memory_limit');"
```

Expected values: `tidb_mem_quota_query=0`, `max_execution_time=0`, `tidb_gc_life_time=24h`,
`tidb_server_memory_limit=80%`. JOB `11d` and JOB-Complex `q24` need the unlimited memory
quota. `11d` alone takes about 5 minutes.

Smoke test (`AS character` must be quoted in TiDB; the search code does this automatically):

```bash
sed 's/AS character,/AS `character`,/' JOB/1a.sql | mysql -h 127.0.0.1 -P 4000 -u root imdbload   # ~1.4 s
mysql -h 127.0.0.1 -P 4000 -u root imdbload < JOB-Complex/q02.sql                                  # ~1.5 s
```

Next, run the experiments: [experiments.md](experiments.md).

## Troubleshooting

| Symptom | Fix |
|---|---|
| `ERROR 8175 ... Out Of Memory Quota` | `tidb_mem_quota_query` is still 1 GB; set it to 0 (step 5) and reconnect |
| `GC life time is shorter than transaction duration` | set `tidb_gc_life_time` to `24h` |
| Root disk fills up | Docker's `data-root` or the CSVs are not on the large disk (steps 0 and 1) |
| `docker.service` fails with `no sockets found via socket activation` after switching from `docker.io` | `sudo systemctl reset-failed docker.service && sudo systemctl enable --now docker.socket docker.service` |
| `Can't connect` right after `up -d` | TiKV is still registering with PD; wait and retry |
