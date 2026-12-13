#!/usr/bin/env bash
# Restore a database backed up by br_backup.sh into a running TiDB v8.5.3 cluster (one TiKV), then load
# the saved optimizer stats so plans match the original server.
# Usage: br_restore.sh BACKUP_DIR DB        e.g. br_restore.sh /data/br_backup imdb_x7o
#   BACKUP_DIR holds <db>/ (BR files), <db>.stats/ (stats JSON) and cluster-env/global_variables.sql.
#   DB must not exist yet.
# Env (defaults = the benchmark/tidb-compose.yml cluster):
#   TIKV_VOLUME     host path that is TiKV's /data/tikv  (default: mountpoint of volume benchmark_job-tikv-data)
#   DOCKER_NETWORK  docker network of the cluster        (default benchmark_default)
#   PD_ADDR         PD address inside that network       (default pd:2379)
#   TIDB_HOST, TIDB_PORT  TiDB MySQL endpoint            (default 127.0.0.1, 4000)
#   APPLY_GLOBALS=0 skip cluster-env/global_variables.sql (the original server's non-default globals:
#                   tidb_mem_quota_query=0, tidb_gc_life_time=24h, collation_connection; default: apply)
#   VERIFY_COUNTS=0 skip the COUNT(*) check against the row counts in the stats files
#   LOG_DIR         where the BR restore log goes (default: current directory)
# With local:// storage every TiKV reads the SST files from its own filesystem, so the files are
# copied into the TiKV data volume first (and removed again afterwards). Needs sudo for docker.
set -euo pipefail
SRC=$(cd "${1:?usage: $0 BACKUP_DIR DB}" && pwd); DB=${2:?usage: $0 BACKUP_DIR DB}
VOL=${TIKV_VOLUME:-$(sudo -n docker volume inspect -f '{{.Mountpoint}}' benchmark_job-tikv-data)}
NET=${DOCKER_NETWORK:-benchmark_default}
PD=${PD_ADDR:-pd:2379}
LOG_DIR=$(cd "${LOG_DIR:-.}" && pwd)
M=(mysql --protocol=tcp -h "${TIDB_HOST:-127.0.0.1}" -P "${TIDB_PORT:-4000}" -u root --local-infile=1)
ts() { date '+%F %T'; }
[[ -d $SRC/$DB && -d $SRC/$DB.stats ]] || { echo "missing $SRC/$DB or $SRC/$DB.stats" >&2; exit 1; }
if [[ -n $("${M[@]}" -N -e "SHOW DATABASES LIKE '$DB'") ]]; then echo "$DB already exists" >&2; exit 1; fi

if [[ ${APPLY_GLOBALS:-1} == 1 && -f $SRC/cluster-env/global_variables.sql ]]; then
  echo "$(ts) apply the original server's non-default globals"; cat "$SRC/cluster-env/global_variables.sql"
  "${M[@]}" < "$SRC/cluster-env/global_variables.sql"
fi
# A freshly restored table has rows but no stats, so auto-analyze could start on it and, finishing after
# LOAD STATS, overwrite the saved stats. Keep it off until the stats are loaded.
AUTO=$("${M[@]}" -N -e "SELECT @@global.tidb_enable_auto_analyze")
restore_auto() { "${M[@]}" -e "SET GLOBAL tidb_enable_auto_analyze = $AUTO"; echo "$(ts) tidb_enable_auto_analyze back to $AUTO"; }
trap restore_auto EXIT
"${M[@]}" -e "SET GLOBAL tidb_enable_auto_analyze = OFF"
echo "$(ts) copy backup into the TiKV volume"
sudo -n mkdir -p "$VOL/br"
sudo -n rm -rf "$VOL/br/$DB"
sudo -n cp -r "$SRC/$DB" "$VOL/br/$DB"
echo "$(ts) BR restore $DB (pd $PD, network $NET)"
sudo -n docker run --rm --network "$NET" -v "$VOL/br:/data/tikv/br" pingcap/br:v8.5.3 /br \
  restore db --pd "$PD" --db "$DB" --storage "local:///data/tikv/br/$DB" --log-file "/data/tikv/br/$DB.restore.log"
sudo -n mv "$VOL/br/$DB.restore.log" "$LOG_DIR/"; sudo -n chown "$(id -u):$(id -g)" "$LOG_DIR/$DB.restore.log"
grep -oE '"[A-Za-z]+ Restore success summary".*' "$LOG_DIR/$DB.restore.log" | head -1 || true
sudo -n rm -rf "$VOL/br/$DB"

echo "$(ts) load stats"
for f in "$SRC/$DB.stats"/*.json; do
  "${M[@]}" -e "LOAD STATS '$f'"
done
"${M[@]}" -e "SHOW STATS_META WHERE db_name='$DB'"

if [[ ${VERIFY_COUNTS:-1} == 1 ]]; then
  echo "$(ts) COUNT(*) vs row counts in the stats files"
  bad=0
  for f in "$SRC/$DB.stats"/*.json; do
    t=$(basename "$f" .json)
    want=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['count'])" "$f")
    got=$("${M[@]}" -N -e "SELECT COUNT(*) FROM \`$DB\`.\`$t\`")
    [[ $got == "$want" ]] && echo "  $t $got OK" || { echo "  $t $got want $want BAD"; bad=1; }
  done
  (( bad == 0 )) || { echo "row counts differ" >&2; exit 1; }
fi
echo "$(ts) done: $DB"
