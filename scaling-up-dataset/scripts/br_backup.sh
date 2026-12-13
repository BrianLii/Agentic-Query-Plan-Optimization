#!/usr/bin/env bash
# BR full backup + exact optimizer stats of scaled databases (serial), for moving them to another server.
# Usage: br_backup.sh [DB ...]        (default: imdb_x5o imdb_x7o)   -> $DEST/<db>/, <db>.br.log, <db>.stats/
# Env: DEST (required) backup directory; TIKV_VOLUME, DOCKER_NETWORK as in br_restore.sh.
# Run only when nothing else uses the DB. Needs sudo for docker.
# With local:// storage TiKV writes the SST files to its own filesystem, so the target sits inside the
# TiKV data volume and is mounted at the same path into the BR container; afterwards it is moved out.
# BR v8.5 does not back up statistics by default, so each table's stats are dumped as JSON from the
# TiDB status port (restore them with LOAD STATS; see ../README.md, "Backup and restore").
set -euo pipefail
DBS=("$@"); [[ ${#DBS[@]} -gt 0 ]] || DBS=(imdb_x5o imdb_x7o)
VOL=${TIKV_VOLUME:-$(sudo -n docker volume inspect -f '{{.Mountpoint}}' benchmark_job-tikv-data)}   # host path of TiKV's /data/tikv
DEST=${DEST:?set DEST to the backup directory}
NET=${DOCKER_NETWORK:-benchmark_default}
M=(mysql --protocol=tcp -h 127.0.0.1 -P 4000 -u root --batch --skip-column-names)
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ts() { date '+%F %T'; }
sudo -n mkdir -p "$VOL/br"; mkdir -p "$DEST"
for db in "${DBS[@]}"; do
  [[ ! -e $DEST/$db ]] || { echo "$DEST/$db exists" >&2; exit 1; }
  echo "$(ts) backup $db"
  sudo -n docker run --rm --network "$NET" -v "$VOL/br:/data/tikv/br" pingcap/br:v8.5.3 /br \
    backup db --pd pd:2379 --db "$db" --storage "local:///data/tikv/br/$db" --log-file "/data/tikv/br/$db.br.log"
  sudo -n mv "$VOL/br/$db" "$VOL/br/$db.br.log" "$DEST/"
  sudo -n chown -R "$(id -u):$(id -g)" "$DEST"
  mkdir -p "$DEST/$db.stats"
  for t in $("${M[@]}" -e "SELECT table_name FROM information_schema.tables WHERE table_schema='$db'"); do
    curl -sf -m 600 "http://127.0.0.1:10080/stats/dump/$db/$t" -o "$DEST/$db.stats/$t.json"
  done
  grep -o '"Database Backup success summary".*' "$DEST/$db.br.log" | head -1
  du -sh "$DEST/$db" "$DEST/$db.stats"
  python3 "$HERE/dump_explain.py" --db "$db" --out "$DEST/cluster-env/explain_$db"   # for checking a restore
done

# The environment the plans and timings depend on (br_restore.sh applies global_variables.sql).
E=$DEST/cluster-env; mkdir -p "$E"
NONDEF="FROM information_schema.variables_info WHERE variable_scope LIKE '%GLOBAL%' AND default_value <> current_value ORDER BY variable_name"
"${M[@]}" -e "SELECT variable_name, default_value, current_value $NONDEF" > "$E/nondefault_global_variables.tsv"
"${M[@]}" -e "SELECT CONCAT('SET GLOBAL ', variable_name, ' = ', QUOTE(current_value), ';') $NONDEF" > "$E/global_variables.sql"
"${M[@]}" -e "SELECT * FROM information_schema.variables_info ORDER BY variable_name" > "$E/all_variables_info.tsv"
"${M[@]}" -e "SHOW CONFIG" > "$E/show_config.tsv"
sudo -n docker image inspect pingcap/tidb:v8.5.3 pingcap/tikv:v8.5.3 pingcap/pd:v8.5.3 pingcap/br:v8.5.3 \
  --format '{{index .RepoTags 0}} {{index .RepoDigests 0}}' > "$E/docker_images.txt"
cp "$HERE/../../benchmark/tidb-compose.yml" "$E/"
{ lscpu; free -g; lsblk -o NAME,SIZE,TYPE,ROTA,MODEL,MOUNTPOINT; uname -a; } > "$E/host.txt" 2>&1
(cd "$DEST" && find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS)
echo "$(ts) done"
