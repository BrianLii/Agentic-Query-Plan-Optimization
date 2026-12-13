#!/usr/bin/env bash
# Run a Dscaler jar on an exported input dir.
# Usage: run_dscaler.sh JAR IN_DIR OUT_DIR SCALE [LOG_PREFIX]
# Logs: LOG_PREFIX.out / .err (default OUT_DIR.out / .err); ends with "exit=<code>".
set -uo pipefail
JAR=${1:?}; IN=${2:?}; OUT=${3:?}; S=${4:?}; LOG=${5:-$OUT}
mkdir -p "$OUT"
/usr/bin/time -v java -Xmx${DSCALER_XMX:-220g} -jar "$JAR" -i "$IN/" -o "$OUT/" -static "$S" \
  > "$LOG.out" 2> "$LOG.err"
echo "exit=$?" >> "$LOG.err"
