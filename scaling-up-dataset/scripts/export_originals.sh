#!/usr/bin/env bash
# Dump the non-key columns of every table Dscaler scales, keyed by original id.
# Usage: export_originals.sh OUT_DIR      (reads imdbload; one-time, ~10 min)
#
# Output: OUT_DIR/<table>.tsv = "id<TAB>col1<TAB>col2..." in mysql --batch escaping
# (\t \n \\ \0). Every value is written as CONCAT('=', col), so a field is either the
# bare word NULL (SQL NULL) or "=<value>" -- no ambiguity with the string 'NULL'.
# Non-key columns = all columns except id and the FK columns Dscaler models.
set -euo pipefail
OUT=${1:?usage: $0 OUT_DIR}
SRC=${SRC_DB:-imdbload}
mkdir -p "$OUT"
MYSQL=(mysql --protocol=tcp -h "${TIDB_HOST:-127.0.0.1}" -P "${TIDB_PORT:-4000}" -u root
       --batch --skip-column-names --quick "$SRC")

declare -A KEYS=(
  [title]="" [name]="" [char_name]="" [company_name]="" [keyword]=""
  [aka_name]="person_id" [aka_title]="movie_id"
  [cast_info]="person_id movie_id person_role_id" [complete_cast]="movie_id"
  [movie_companies]="movie_id company_id" [movie_info]="movie_id" [movie_info_idx]="movie_id"
  [movie_keyword]="movie_id keyword_id" [movie_link]="movie_id linked_movie_id"
  [person_info]="person_id"
)
for t in "${!KEYS[@]}"; do
  cols=$("${MYSQL[@]}" -e "SELECT column_name FROM information_schema.columns
          WHERE table_schema='$SRC' AND table_name='$t' ORDER BY ordinal_position")
  sel="id"
  hdr="id"
  for c in $cols; do
    [[ $c == id || " ${KEYS[$t]} " == *" $c "* ]] && continue
    sel+=", CONCAT('=', \`$c\`)"
    hdr+=$'\t'"$c"
  done
  echo "exporting $t: $hdr" | tr '\t' ' '
  printf '%s\n' "$hdr" > "$OUT/$t.cols"
  "${MYSQL[@]}" -e "SELECT $sel FROM \`$t\` ORDER BY id" > "$OUT/$t.tsv" &
done
wait
"${MYSQL[@]}" -e "SELECT table_name, column_name FROM information_schema.columns
    WHERE table_schema='$SRC' ORDER BY table_name, ordinal_position" |
  python3 -c 'import sys, json; d = {}
for l in sys.stdin: t, c = l.split(); d.setdefault(t, []).append(c)
print(json.dumps(d))' > "$OUT/columns.json"
wc -l "$OUT"/*.tsv
