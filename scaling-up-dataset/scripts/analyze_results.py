#!/usr/bin/env python3
"""Summarize run_queries.py results: runtime ratio of each scaled DB vs imdbload.

Usage: analyze_results.py [--base imdbload] [--dbs imdb_x2,imdb_x5,imdb_x7] [--out results/summary.md]
Scale factor of imdb_xN is N. Writes a markdown report and results/summary.json.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import statistics
from pathlib import Path

RES = Path(__file__).resolve().parents[1] / "results"


def load(db: str) -> dict[str, dict]:
    p = RES / f"{db}.jsonl"
    return {r["query"]: r for r in map(json.loads, p.read_text().splitlines())} if p.exists() else {}


def gmean(xs):
    return math.exp(sum(map(math.log, xs)) / len(xs)) if xs else float("nan")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="imdbload")
    ap.add_argument("--dbs", default="imdb_x2,imdb_x5,imdb_x7")
    ap.add_argument("--out", default=str(RES / "summary.md"))
    a = ap.parse_args()
    dbs = [d for d in a.dbs.split(",") if (RES / f"{d}.jsonl").exists()]
    base = load(a.base)
    data = {d: load(d) for d in dbs}
    scale = {d: float(re.search(r"x(\d+)", d).group(1)) for d in dbs}
    queries = list(base)
    lines = ["# JOB / JOB-Complex default-plan runtime on Dscaler-scaled IMDb", "",
             f"Base: `{a.base}` (1x). Median of timed runs (see run_queries.py). "
             "ratio = runtime(scaled) / runtime(1x); the 'expected' ratio is the scale factor.", ""]
    summary = {}
    for suite, pick in (("JOB", lambda q: not q.startswith("q")), ("JOB-Complex", lambda q: q.startswith("q")),
                        ("all", lambda q: True)):
        qs = [q for q in queries if pick(q) and base[q].get("median_ms")]
        lines += [f"## {suite} ({len(qs)} queries)", "",
                  "| DB | scale | sum 1x (s) | sum scaled (s) | sum ratio | geomean ratio | median ratio | "
                  "p10-p90 ratio | errors/timeouts |", "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
        for d in dbs:
            ok = [q for q in qs if data[d].get(q, {}).get("median_ms")]
            bad = [q for q in qs if q in data[d] and not data[d][q].get("median_ms")]
            r = sorted(data[d][q]["median_ms"] / base[q]["median_ms"] for q in ok)
            s1 = sum(base[q]["median_ms"] for q in ok) / 1000
            s2 = sum(data[d][q]["median_ms"] for q in ok) / 1000
            p = lambda f: r[min(len(r) - 1, int(f * len(r)))] if r else float("nan")
            lines.append(f"| {d} | {scale[d]:.0f} | {s1:.1f} | {s2:.1f} | {s2 / s1:.2f} | {gmean(r):.2f} | "
                         f"{statistics.median(r) if r else float('nan'):.2f} | {p(0.1):.2f}-{p(0.9):.2f} | "
                         f"{len(bad)} {' '.join(bad)} |")
            summary.setdefault(suite, {})[d] = {"scale": scale[d], "n": len(ok), "sum_1x_s": s1, "sum_scaled_s": s2,
                                                "geomean_ratio": gmean(r), "median_ratio": statistics.median(r) if r else None,
                                                "errors": bad}
        lines.append("")
    lines += ["## Per query (median seconds; ratio vs 1x; `E` = result empty)", "",
              "| query | 1x | " + " | ".join(f"{d} | ratio" for d in dbs) + " |",
              "|---|---:|" + "---:|---:|" * len(dbs)]
    for q in queries:
        b = base[q].get("median_ms")
        row = [q, f"{b / 1000:.2f}" if b else "ERR"]
        for d in dbs:
            r = data[d].get(q, {})
            m = r.get("median_ms")
            row += [(f"{m / 1000:.2f}" + (" E" if r.get("empty") else "")) if m else ("TIMEOUT" if r.get("timed_out") else ("ERR" if r else "-")),
                    f"{m / b:.2f}" if m and b else "-"]
        lines.append("| " + " | ".join(row) + " |")
    Path(a.out).write_text("\n".join(lines) + "\n")
    (RES / "summary.json").write_text(json.dumps(summary, indent=1) + "\n")
    print("\n".join(lines[:4 + 3 * (len(dbs) + 4)]))


if __name__ == "__main__":
    main()
