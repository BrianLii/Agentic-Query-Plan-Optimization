#!/usr/bin/env bash
# Beam search on a scaled database, with the settings used for the 7x experiment:
# no per-query time cap, 1 h statement cap, 80 GiB session memory quota, and spilling to disk
# turned off globally during the run (restored afterwards). Finished queries are skipped.
#
# Usage: run_scaled_search.sh DB OUT_DIR QUERY...
#   e.g. run_scaled_search.sh imdb_x7o ongoing-search-beam-x7o 11d 19d 11c q19
# Env: MODEL (default claude-haiku-5-5), EFFORT (default medium), BUDGET (default 8).
set -euo pipefail
DB=${1:?usage: $0 DB OUT_DIR QUERY...}; OUT=$(mkdir -p "${2:?usage: $0 DB OUT_DIR QUERY...}" && cd "$2" && pwd); shift 2
(( $# )) || { echo "no queries given" >&2; exit 1; }
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../.." && pwd)
M=(mysql --protocol=tcp -h 127.0.0.1 -P 4000 -u root --batch --skip-column-names)
ts() { date '+%F %T'; }

SPILL=$("${M[@]}" -e "SELECT @@global.tidb_enable_tmp_storage_on_oom")
restore() { "${M[@]}" -e "SET GLOBAL tidb_enable_tmp_storage_on_oom = $SPILL" && echo "$(ts) restored tidb_enable_tmp_storage_on_oom=$SPILL"; }
trap restore EXIT
"${M[@]}" -e "SET GLOBAL tidb_enable_tmp_storage_on_oom = OFF"

mkdir -p "$OUT/logs"
LOG=$OUT/logs/$DB-$(date +%Y%m%d-%H%M%S).log
echo "$(ts) beam search on $DB, $# queries (log $LOG)"
cd "$ROOT"
export PLANSEARCH_DB=$DB PLANSEARCH_OUT=$OUT
PLANSEARCH_MAX_EXEC_MS=3600000 PLANSEARCH_MEM_QUOTA=$((80 * 1024**3)) \
  python3 -u search/beamsearch.py run "$@" --model "${MODEL:-claude-haiku-5-5}" --effort "${EFFORT:-medium}" \
  --budget "${BUDGET:-8}" --time-cap-min inf 2>&1 | tee "$LOG"
python3 search/beamsearch.py report > /dev/null || true
echo "$(ts) done; summary in $OUT/summary.md"
