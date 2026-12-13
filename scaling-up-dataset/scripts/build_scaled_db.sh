#!/usr/bin/env bash
# Build a scaled JOB database in TiDB from a Dscaler output directory.
# Usage: build_scaled_db.sh DSCALER_OUT DB_NAME [WORK_DIR]
#   e.g. build_scaled_db.sh $DSCALER_WORK/out_x2 imdb_x2o
# WORK_DIR defaults to $DSCALER_WORK/load_<DB_NAME>.
# Needs ORIG_DIR (default $DSCALER_WORK/orig) from export_originals.sh.
# DB_NAME is dropped and recreated; imdbload is only read.
# MATERIALIZE_ONLY=1: only write the CSVs; REUSE_CSV=1: load CSVs written by such a run.
# LAYOUT=original (default) or dscaler: row-id order, see materialize.py.
set -euo pipefail
OUT=${1:?usage: $0 DSCALER_OUT DB_NAME [WORK_DIR]}
DB=${2:?usage: $0 DSCALER_OUT DB_NAME [WORK_DIR]}
WORK=${3:-${DSCALER_WORK:?set DSCALER_WORK or pass WORK_DIR}/load_$DB}
ORIG=${ORIG_DIR:-${DSCALER_WORK:?set DSCALER_WORK or ORIG_DIR}/orig}
SRC=${SRC_DB:-imdbload}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
BENCH=$(cd "$HERE/../../benchmark" && pwd)
[[ $DB != "$SRC" ]] || { echo "refusing to overwrite $SRC" >&2; exit 1; }
M=(mysql --protocol=tcp -h "${TIDB_HOST:-127.0.0.1}" -P "${TIDB_PORT:-4000}" -u root --batch --skip-column-names)
ts() { date +%H:%M:%S; }

if [[ ${REUSE_CSV:-0} == 1 && -f "$WORK/rows.json" && -d "$WORK/csv" ]]; then
  echo "$(ts) reusing materialized CSVs in $WORK/csv"      # MATERIALIZE_ONLY=1 run earlier
else
  echo "$(ts) materialize -> $WORK/csv"
  rm -rf "$WORK"; mkdir -p "$WORK"
  python3 "$HERE/materialize.py" --dscaler-out "$OUT" --orig "$ORIG" --out "$WORK/csv" --db "$DB" --layout "${LAYOUT:-original}"
  mv "$WORK/csv/rows.json" "$WORK/rows.json"
fi
[[ ${MATERIALIZE_ONLY:-0} == 1 ]] && { echo "$(ts) materialized only"; exit 0; }

echo "$(ts) create $DB (JOB schema + 23 indexes, empty), copy dimension tables"
sed "s/imdbload/$DB/g" "$BENCH/tidb-schema.sql" | "${M[@]}"
sed "s/imdbload/$DB/g" "$BENCH/tidb-indexes.sql" | "${M[@]}"
DIMS="kind_type company_type comp_cast_type info_type link_type role_type"
for t in $DIMS; do "${M[@]}" -e "INSERT INTO \`$DB\`.$t SELECT * FROM \`$SRC\`.$t"; done

echo "$(ts) tidb-lightning"
bash "$HERE/run_lightning.sh" "$WORK"
bash "$HERE/finalize_scaled_db.sh" "$DB" "$WORK"      # ANALYZE, row counts, remove CSVs
