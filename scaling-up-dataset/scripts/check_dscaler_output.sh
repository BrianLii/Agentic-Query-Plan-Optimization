#!/usr/bin/env bash
# Check a Dscaler output dir: every table has int(scale * n) rows and every FK is in range.
# Usage: check_dscaler_output.sh IN_DIR OUT_DIR SCALE      (prints OK / DIFF / BAD per line)
IN=$1; OUT=$2; S=$3
declare -A N
while read -r t k n u; do read -r hdr; N[$t]=$(wc -l < "$OUT/$t.txt"); want=$(python3 -c "print(int($n*$S))"); echo "$t rows ${N[$t]} want $want $([[ ${N[$t]} == $want ]] && echo OK || echo DIFF)"; done < "$IN/config.txt"
while read -r t k n u; do read -r hdr; i=2; for f in $(echo "$hdr" | tr '\t' '\n' | grep -- '-'); do ref=${f#*-}; ref=${ref%%:*}; awk -v c=$i -v n=${N[$ref]} -v t="$t.$f" 'BEGIN{mx=-1;mn=1e18} {if($c>mx)mx=$c; if($c<mn)mn=$c} END{print "  fk", t, "range", mn, mx, "ref rows", n, (NR>0 && mn>=0 && mx<n)?"OK":"BAD"}' "$OUT/$t.txt"; i=$((i+1)); done; done < "$IN/config.txt"
