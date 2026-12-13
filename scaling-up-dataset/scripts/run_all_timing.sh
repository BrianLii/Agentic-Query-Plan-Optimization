#!/usr/bin/env bash
# Time all 143 JOB + JOB-Complex queries on each database in turn.
# Usage: run_all_timing.sh [DB ...]          default plans   -> results/<db>.jsonl
#        PIN=1 run_all_timing.sh [DB ...]    1x plans pinned -> results/<db>.pinned.jsonl
#        (default DBs: imdbload imdb_x2o imdb_x5o imdb_x7o)
# PIN uses results/plan_hints_imdbload.json (extract_plan_hints.py, run soon after the
# imdbload default pass). Run only when nothing else uses the machine (no Dscaler /
# lightning / materialize / searches): only one query may run on the DB at a time.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
DBS=("$@"); [[ ${#DBS[@]} -gt 0 ]] || DBS=(imdbload imdb_x2o imdb_x5o imdb_x7o)
busy=$(ps -eo cmd | grep -E '^(java |python3 .*(materialize|search/(beam)?search)\.py|/tidb-lightning)' || true)
if [[ -n $busy ]]; then
  echo "something else is running; refusing to time:" >&2; echo "$busy" >&2; exit 1
fi
PINARG=(); [[ ${PIN:-0} == 1 ]] && PINARG=(--pin-plans "$HERE/../results/plan_hints_imdbload.json")
for db in "${DBS[@]}"; do
  python3 -u "$HERE/run_queries.py" --db "$db" "${PINARG[@]}"
done
