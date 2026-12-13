#!/usr/bin/env bash
# Physical import of materialize.py CSVs with tidb-lightning (same version as TiDB).
# Usage: run_lightning.sh WORK_DIR        (WORK_DIR/csv holds <db>.<table>.<seq>.csv)
# The target tables must already exist and be empty. Sorted KV files go to
# WORK_DIR/sorted-kv (put WORK_DIR on a large disk) and are removed afterwards.
set -euo pipefail
WORK=$(cd "${1:?usage: $0 WORK_DIR}" && pwd)
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
cp "$HERE/lightning.toml.in" "$WORK/lightning.toml"
rm -rf "$WORK/sorted-kv"
sudo docker run --rm --user "$(id -u):$(id -g)" --network benchmark_default -v "$WORK:/work" \
  pingcap/tidb-lightning:v8.5.3 /tidb-lightning -config /work/lightning.toml
rm -rf "$WORK/sorted-kv"
grep -E 'the whole procedure completed|ERROR|checksum' "$WORK/lightning.log" | tail -20
