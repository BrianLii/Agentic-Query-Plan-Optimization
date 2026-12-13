#!/usr/bin/env bash
# Build the modified Dscaler used for the scaled databases.
#
#   bash scaling-up-dataset/setup_dscaler_fixed.sh
#
# Clones upstream Dscaler into DscalerSource/ (pinned commit) if it is not there yet, creates
# DscalerFixed/ as a git worktree of it (branch scale-fixes), applies dscaler-scale-fixes.patch
# and builds DscalerFixed/dist-fixed/Dscaler.jar. `git -C DscalerFixed diff master` shows the
# changes (vendored CommonLibs + race fix, overflow guards, sparse 2-FK writer, build.sh).
# Needs git and a JDK (tested with OpenJDK 17).
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
SRC=$HERE/DscalerSource
DST=$HERE/DscalerFixed
UPSTREAM=https://github.com/jayCool/DscalerSource.git
COMMIT=2d9d78f4a51c224ae301e85f3ba02c6c14770b3c
[[ ! -e $DST ]] || { echo "$DST already exists" >&2; exit 1; }
[[ -e $SRC/.git ]] || git clone -q "$UPSTREAM" "$SRC"
git -C "$SRC" worktree add -q -b scale-fixes "$DST" "$COMMIT"
git -C "$DST" apply "$HERE/dscaler-scale-fixes.patch"
bash "$DST/build.sh"
echo "built $DST/dist-fixed/Dscaler.jar"
