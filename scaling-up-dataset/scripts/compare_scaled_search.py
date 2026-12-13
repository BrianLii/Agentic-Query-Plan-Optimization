#!/usr/bin/env python3
"""Compare beam-search results on a scaled DB with the 1x results, per query -> markdown.

Usage: compare_scaled_search.py BASE_DIR SCALED_DIR SCALE [QUERY ...]
  BASE_DIR    search output on imdbload (1x), e.g. ongoing-search-beam
  SCALED_DIR  search output on the scaled DB, e.g. ongoing-search-beam-x7o
  QUERY ...   default: every query in SCALED_DIR, ordered by 1x default-plan (A) median, longest first
Columns: A = default plan (root) median, W = winner median; "A ratio" = scaled A / 1x A.
"Recovered" = W_scaled <= SCALE * A_1x (the found plan beats the linearly scaled 1x default plan).
"""
import json
import math
import statistics
import sys
from pathlib import Path


def load(d, q):
    f = Path(d) / ("job-complex" if q.startswith("q") else "job") / q / "result.json"
    return json.loads(f.read_text()) if f.exists() else None


def geo(v):
    return math.exp(sum(map(math.log, v)) / len(v))


def spearman(a, b):
    def rank(v):
        r = [0] * len(v)
        for k, i in enumerate(sorted(range(len(v)), key=lambda i: v[i])):
            r[i] = k
        return r
    ra, rb, n = rank(a), rank(b), len(a)
    return 1 - 6 * sum((x - y) ** 2 for x, y in zip(ra, rb)) / (n * (n * n - 1))


def main():
    base, scaled, s = sys.argv[1], sys.argv[2], float(sys.argv[3])
    qs = sys.argv[4:] or [p.parent.name for p in Path(scaled).glob("*/*/result.json")]
    qs = sorted(qs, key=lambda q: -load(base, q)["root_median"])
    print(f"| # | query | 1x A | 1x W | 1x speedup | {s:g}x A | {s:g}x W | {s:g}x speedup | A ratio | W ratio | recovered |")
    print("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|")
    rows = []
    for i, q in enumerate(qs, 1):
        a, b = load(base, q), load(scaled, q)
        a1, w1 = a["root_median"] / 1e3, a["winner"]["median"] / 1e3
        if not b:
            print(f"| {i} | {q} | {a1:.1f} s | {w1:.2f} s | {a1 / w1:.2f}x | – | – | – | – | – | no result |")
            continue
        a7, w7 = b["root_median"] / 1e3, b["winner"]["median"] / 1e3
        rows.append({"r": a7 / a1, "s1": a1 / w1, "s7": a7 / w7})
        print(f"| {i} | {q} | {a1:.1f} s | {w1:.2f} s | {a1 / w1:.2f}x | {a7:.1f} s | {w7:.2f} s | "
              f"**{a7 / w7:.2f}x** | {a7 / a1:.1f}x | {w7 / w1:.1f}x | {'yes' if w7 <= s * a1 else 'no'} |")
    s1, s7, r = [x["s1"] for x in rows], [x["s7"] for x in rows], [x["r"] for x in rows]
    print(f"\n{len(rows)} queries with results. Speedup median {statistics.median(s1):.2f}x -> "
          f"{statistics.median(s7):.2f}x, geomean {geo(s1):.2f}x -> {geo(s7):.2f}x; "
          f"better at {s:g}x: {sum(b > a for a, b in zip(s1, s7))}, worse: {sum(b < a for a, b in zip(s1, s7))}.")
    print(f"Spearman(A ratio, {s:g}x speedup / 1x speedup) = {spearman(r, [b / a for a, b in zip(s1, s7)]):.2f}; "
          f"Spearman(A ratio, {s:g}x speedup) = {spearman(r, s7):.2f}.")


if __name__ == "__main__":
    main()
