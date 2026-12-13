#!/usr/bin/env bash
# Export the key structure of imdbload (TiDB) into Dscaler's input format.
#
# Usage: export_dscaler_input.sh OUT_DIR
#
# Dscaler (CommonLibs ReadFullTable.loadTableFKOption) needs, per table, a
# tab-separated file "<pk> <fk1> .. <fkK> <nonkeys...>" where every key is a
# dense 0-based int (it is used as an array index) and no FK is NULL/dangling.
# Non-keys are tokenized on whitespace, so instead of real IMDb text we pass a
# single integer non-key token: the ORIGINAL row id. Dscaler copies the non-key
# token of a matching original tuple onto every synthetic tuple (paper §5.4),
# and materialize.py joins it back to imdbload to restore all columns.
#
# Modeling (see ../README.md):
#   * key tables: title, name, char_name, company_name, keyword + 10 fact tables
#   * dimension FKs (kind_id, info_type_id, role_id, ...) are non-key attributes;
#     the 6 dimension tables are copied verbatim, never scaled.
#   * cast_info is split into two Dscaler tables: cast_info_r (person, movie,
#     char_name; person_role_id NOT NULL) and cast_info_n (person, movie;
#     person_role_id NULL, 54% of rows). Both feed title/name joint degrees.
#     (A single NULL-sentinel char_name row would have degree 34M, which makes
#     Dscaler's EdgeAdjust O(#degrees x maxDegree) ~ 8e10 and never finish.)
#     cast_info_n lists movie_id first: Dscaler's 2-FK writer scans the first FK's
#     joint-degree group once per RV entry, and name groups are huge (hours) while
#     title groups are small.
#   * title has one id gap (4730948); title index = id-1-(id>4730948).
#   * 10 aka_title / 268 movie_link rows with dangling title refs are dropped.
set -euo pipefail

OUT=${1:?usage: $0 OUT_DIR}
mkdir -p "$OUT"
MYSQL=(mysql --protocol=tcp -h "${TIDB_HOST:-127.0.0.1}" -P "${TIDB_PORT:-4000}" -u root
       --batch --skip-column-names --quick "${SRC_DB:-imdbload}")
q() { "${MYSQL[@]}" -e "$1"; }

GAP=$(q "SELECT MIN(t.id+1) FROM title t LEFT JOIN title u ON u.id=t.id+1
         WHERE u.id IS NULL AND t.id < (SELECT MAX(id) FROM title)")
N_CHAR=$(q "SELECT COUNT(*) FROM char_name")
[[ $(q "SELECT MAX(id) FROM char_name") == "$N_CHAR" ]] || { echo "char_name ids not dense" >&2; exit 1; }
for t in name company_name keyword aka_name cast_info complete_cast movie_companies \
         movie_info movie_info_idx movie_keyword movie_link person_info; do
  read -r c m < <(q "SELECT COUNT(*), MAX(id) FROM $t")
  [[ $c == "$m" ]] || { echo "$t ids not dense ($c rows, max $m)" >&2; exit 1; }
done
[[ $(q "SELECT COUNT(*) FROM title") == $(( $(q "SELECT MAX(id) FROM title") - 1 )) ]] \
  || { echo "title must have exactly one id gap" >&2; exit 1; }
MV() { echo "($1 - 1 - ($1 > $GAP))"; }   # title id -> dense index

echo "title gap=$GAP"

dump() {  # table, select (ordered so that row k has pk index k)
  echo "exporting $1 ..."
  q "$2" > "$OUT/$1.txt"
}
renumber() {  # replace column 1 by 0..n-1 (for filtered tables)
  awk 'BEGIN{OFS="\t"} {$1=NR-1; print}' "$OUT/$1.txt" > "$OUT/$1.tmp" && mv "$OUT/$1.tmp" "$OUT/$1.txt"
}

dump title          "SELECT $(MV id), id FROM title ORDER BY id"
dump name           "SELECT id-1, id FROM name ORDER BY id"
dump company_name   "SELECT id-1, id FROM company_name ORDER BY id"
dump keyword        "SELECT id-1, id FROM keyword ORDER BY id"
dump char_name      "SELECT id-1, id FROM char_name ORDER BY id"

dump aka_name        "SELECT id-1, person_id-1, id FROM aka_name ORDER BY id"
dump aka_title       "SELECT a.id, $(MV a.movie_id), a.id FROM aka_title a JOIN title t ON t.id=a.movie_id ORDER BY a.id"
renumber aka_title
dump cast_info_r     "SELECT id, person_id-1, $(MV movie_id), person_role_id-1, id FROM cast_info WHERE person_role_id IS NOT NULL ORDER BY id"
renumber cast_info_r
dump cast_info_n     "SELECT id, $(MV movie_id), person_id-1, id FROM cast_info WHERE person_role_id IS NULL ORDER BY id"
renumber cast_info_n
dump complete_cast   "SELECT id-1, $(MV movie_id), id FROM complete_cast ORDER BY id"
dump movie_companies "SELECT id-1, $(MV movie_id), company_id-1, id FROM movie_companies ORDER BY id"
dump movie_info      "SELECT id-1, $(MV movie_id), id FROM movie_info ORDER BY id"
dump movie_info_idx  "SELECT id-1, $(MV movie_id), id FROM movie_info_idx ORDER BY id"
dump movie_keyword   "SELECT id-1, $(MV movie_id), keyword_id-1, id FROM movie_keyword ORDER BY id"
dump movie_link      "SELECT m.id, $(MV m.movie_id), $(MV m.linked_movie_id), m.id FROM movie_link m JOIN title t ON t.id=m.linked_movie_id ORDER BY m.id"
renumber movie_link
dump person_info     "SELECT id-1, person_id-1, id FROM person_info ORDER BY id"

# config.txt: "<table> <#FKs> <#tuples> <unique>" then "<pk> <fk-T:pk>... nonKeys".
# Of the multi-FK tables only movie_keyword has no repeated FK rows.
rows() { wc -l < "$OUT/$1.txt" | tr -d ' '; }
{
  for t in title name company_name keyword char_name; do
    printf '%s\t0\t%s\tfalse\nid\tnonKeys\n' "$t" "$(rows $t)"
  done
  printf 'aka_name\t1\t%s\tfalse\nid\tperson_id-name:id\tnonKeys\n' "$(rows aka_name)"
  printf 'aka_title\t1\t%s\tfalse\nid\tmovie_id-title:id\tnonKeys\n' "$(rows aka_title)"
  printf 'cast_info_r\t3\t%s\tfalse\nid\tperson_id-name:id\tmovie_id-title:id\tperson_role_id-char_name:id\tnonKeys\n' "$(rows cast_info_r)"
  printf 'cast_info_n\t2\t%s\tfalse\nid\tmovie_id-title:id\tperson_id-name:id\tnonKeys\n' "$(rows cast_info_n)"
  printf 'complete_cast\t1\t%s\tfalse\nid\tmovie_id-title:id\tnonKeys\n' "$(rows complete_cast)"
  printf 'movie_companies\t2\t%s\tfalse\nid\tmovie_id-title:id\tcompany_id-company_name:id\tnonKeys\n' "$(rows movie_companies)"
  printf 'movie_info\t1\t%s\tfalse\nid\tmovie_id-title:id\tnonKeys\n' "$(rows movie_info)"
  printf 'movie_info_idx\t1\t%s\tfalse\nid\tmovie_id-title:id\tnonKeys\n' "$(rows movie_info_idx)"
  printf 'movie_keyword\t2\t%s\ttrue\nid\tmovie_id-title:id\tkeyword_id-keyword:id\tnonKeys\n' "$(rows movie_keyword)"
  printf 'movie_link\t2\t%s\tfalse\nid\tmovie_id-title:id\tlinked_movie_id-title:id\tnonKeys\n' "$(rows movie_link)"
  printf 'person_info\t1\t%s\tfalse\nid\tperson_id-name:id\tnonKeys\n' "$(rows person_info)"
} > "$OUT/config.txt"
printf 'title_gap\t%s\n' "$GAP" > "$OUT/export-meta.tsv"
cat "$OUT/config.txt"
