#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT_DIR=$(cd "$SCRIPT_DIR/../.." && pwd)
DATA_DIR=${DATA_DIR:-"$ROOT_DIR/benchmark/generated"}
RESULT_DIR=${RESULT_DIR:-"$ROOT_DIR/benchmark/results"}
MYSQL_CLI=${MYSQL_CLI:-mysql}
TIDB_HOST=${TIDB_HOST:-127.0.0.1}
TIDB_PORT=${TIDB_PORT:-4000}
TIDB_USER=${TIDB_USER:-root}
TIDB_DATABASE=${TIDB_DATABASE:-imdbload}
LOAD_CHUNK_TABLE=${LOAD_CHUNK_TABLE:-}
LOAD_CHUNK_LINES=${LOAD_CHUNK_LINES:-0}
LOAD_TABLES=${LOAD_TABLES:-}

mysql_args=(--protocol=tcp --local-infile=1 -h "$TIDB_HOST" -P "$TIDB_PORT" -u "$TIDB_USER")
run_mysql() {
  if [[ -n "${TIDB_PASSWORD:-}" ]]; then
    MYSQL_PWD="$TIDB_PASSWORD" "$MYSQL_CLI" "${mysql_args[@]}" "$@"
  else
    "$MYSQL_CLI" "${mysql_args[@]}" "$@"
  fi
}

if [[ ! -f "$DATA_DIR/static-data.sql" ]]; then
  echo "missing prepared data: $DATA_DIR/static-data.sql" >&2
  echo "run: python benchmark/scripts/prepare_imdb.py" >&2
  exit 1
fi

all_tables=(
  aka_name aka_title cast_info char_name company_name complete_cast keyword
  movie_companies movie_info movie_info_idx movie_keyword movie_link name
  person_info title
)
if [[ -n "$LOAD_TABLES" ]]; then
  IFS=',' read -r -a tables <<< "$LOAD_TABLES"
  for table in "${tables[@]}"; do
    if [[ ! " ${all_tables[*]} " == *" $table "* ]]; then
      echo "unsupported LOAD_TABLES entry: $table" >&2
      exit 1
    fi
  done
else
  tables=("${all_tables[@]}")
fi

run_mysql < "$ROOT_DIR/benchmark/tidb-schema.sql"
run_mysql < "$DATA_DIR/static-data.sql"

load_file() {
  local table=$1
  local file=$2
  local load_sql
  load_sql="LOAD DATA LOCAL INFILE '$file' INTO TABLE \`$table\` FIELDS TERMINATED BY ',' ENCLOSED BY '\"' ESCAPED BY '\"' LINES TERMINATED BY '\\n';"
  for attempt in 1 2 3; do
    if run_mysql "$TIDB_DATABASE" --execute "$load_sql"; then
      return 0
    fi
    echo "Retrying $table (attempt $((attempt + 1))/3)..." >&2
    sleep 5
  done
  return 1
}

for table in "${tables[@]}"; do
  file="$DATA_DIR/csv/$table.csv"
  if [[ ! -f "$file" ]]; then
    echo "missing CSV: $file" >&2
    exit 1
  fi
  if [[ "$file" == *"'"* ]]; then
    echo "CSV path contains an unsupported single quote: $file" >&2
    exit 1
  fi
  echo "Loading $table..."
  if [[ "$table" == "$LOAD_CHUNK_TABLE" && "$LOAD_CHUNK_LINES" -gt 0 ]]; then
    chunk_dir=$(mktemp -d "$DATA_DIR/.load-${table}.XXXXXX")
    trap 'if [[ -n "${chunk_dir:-}" && -d "$chunk_dir" ]]; then rm -rf "$chunk_dir"; fi' EXIT
    split -l "$LOAD_CHUNK_LINES" "$file" "$chunk_dir/part-"
    for chunk in "$chunk_dir"/part-*; do
      echo "Loading $table chunk $(basename "$chunk")..."
      load_file "$table" "$chunk"
    done
    rm -rf "$chunk_dir"
    chunk_dir=
    trap - EXIT
  else
    load_file "$table" "$file"
  fi
done

run_mysql < "$ROOT_DIR/benchmark/tidb-indexes.sql"
mkdir -p "$RESULT_DIR"
row_counts="$RESULT_DIR/load-row-counts.tsv"
printf 'table\trows\n' > "$row_counts"
for table in kind_type company_type comp_cast_type info_type link_type role_type "${tables[@]}"; do
  rows=$(run_mysql "$TIDB_DATABASE" --batch --skip-column-names --execute "SELECT COUNT(*) FROM \`$table\`;" | tr -d '\r')
  printf '%s\t%s\n' "$table" "$rows" >> "$row_counts"
done

echo "ANALYZE TABLE for JOB tables..."
for table in kind_type company_type comp_cast_type info_type link_type role_type "${tables[@]}"; do
  run_mysql "$TIDB_DATABASE" --execute "ANALYZE TABLE \`$table\`;" >/dev/null
done
echo "Loaded TiDB database '$TIDB_DATABASE'. Row counts: $row_counts"
