#!/usr/bin/env bash
# Post-load steps for a scaled DB: ANALYZE every table, compare row counts with the
# materialized CSV counts (WORK_DIR/rows.json) and with imdbload, remove the CSVs.
# Usage: finalize_scaled_db.sh DB_NAME [WORK_DIR]
set -euo pipefail
DB=${1:?usage: $0 DB_NAME [WORK_DIR]}
WORK=${2:-${DSCALER_WORK:?set DSCALER_WORK or pass WORK_DIR}/load_$DB}
SRC=${SRC_DB:-imdbload}
M=(mysql --protocol=tcp -h "${TIDB_HOST:-127.0.0.1}" -P "${TIDB_PORT:-4000}" -u root --batch --skip-column-names)
ts() { date +%H:%M:%S; }
grep -q 'the whole procedure completed' "$WORK/lightning.log" || { echo "lightning did not complete" >&2; exit 1; }
rm -rf "$WORK/csv"

echo "$(ts) ANALYZE"
TABLES="kind_type company_type comp_cast_type info_type link_type role_type aka_name aka_title cast_info
        char_name company_name complete_cast keyword movie_companies movie_info movie_info_idx movie_keyword
        movie_link name person_info title"
for t in $TABLES; do "${M[@]}" "$DB" -e "ANALYZE TABLE \`$t\`" >/dev/null; done

echo "$(ts) row counts"
printf 'table\tscaled\toriginal\tratio\n' > "$WORK/row-counts.tsv"
for t in $TABLES; do
  n=$("${M[@]}" "$DB" -e "SELECT COUNT(*) FROM \`$t\`"); m=$("${M[@]}" "$SRC" -e "SELECT COUNT(*) FROM \`$t\`")
  printf '%s\t%s\t%s\t%.3f\n' "$t" "$n" "$m" "$(echo "$n/$m" | bc -l)" >> "$WORK/row-counts.tsv"
done
column -t "$WORK/row-counts.tsv"
python3 - "$WORK/rows.json" "$WORK/row-counts.tsv" <<'EOF'
import json, sys
want = json.load(open(sys.argv[1]))
got = {l.split("\t")[0]: int(l.split("\t")[1]) for l in list(open(sys.argv[2]))[1:]}
bad = {t: (n, got.get(t)) for t, n in want.items() if got.get(t) != n}
sys.exit(f"row count mismatch (csv, db): {bad}" if bad else 0)
EOF
echo "$(ts) done: $DB"
