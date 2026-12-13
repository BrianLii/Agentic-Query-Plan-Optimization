#!/usr/bin/env python3
"""Time JOB / JOB-Complex default plans (no hints) on one database.

Usage: run_queries.py --db imdb_x2 [--suite all|job|job-complex] [--queries 1a,q02]
                      [--out results/imdb_x2.jsonl] [--pin-plans results/plan_hints_imdbload.json]

--pin-plans runs each query with the plan it used on the base DB (TiDB plan hints from
extract_plan_hints.py), so the scaled DB is measured with the same plan; output then
defaults to results/<db>.pinned.jsonl.

Per query: 1 warm-up run (discarded), then 3 timed runs (median), or 1 timed run when
the warm-up took longer than --long-ms. Strictly sequential: only one query runs on
the DB at a time (project rule). Appends one JSON line per query; queries already in
the output file are skipped, so a rerun continues -- but delete the file to restart a
database from scratch (results must come from one uninterrupted setting).
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import subprocess
import time
from pathlib import Path

PA = Path(__file__).resolve().parents[2]          # repository root


def queries(suite: str) -> list[str]:
    def key(n):
        m = re.fullmatch(r"(\d+)([a-z]+)", n)
        return int(m.group(1)), m.group(2)
    job = sorted((p.stem for p in (PA / "JOB").glob("*.sql")), key=key)
    cx = sorted(p.stem for p in (PA / "JOB-Complex").glob("q[0-9][0-9].sql"))
    return {"job": job, "job-complex": cx, "all": job + cx}[suite]


def sql_of(q: str) -> str:
    path = PA / ("JOB-Complex" if re.fullmatch(r"q\d\d", q) else "JOB") / f"{q}.sql"
    text = path.read_text().replace("AS character,", "AS `character`,")
    return text.strip().rstrip(";").strip()


def run(db: str, sql: str, cap_ms: int) -> tuple[float, str | None, str]:
    cmd = ["mysql", "--protocol=tcp", "-h", "127.0.0.1", "-P", "4000", "-u", "root", db,
           "--batch", "--skip-column-names"]
    script = f"SET SESSION max_execution_time = {cap_ms};\n{sql};\n"
    t0 = time.perf_counter()
    p = subprocess.run(cmd, input=script, capture_output=True, text=True)
    ms = (time.perf_counter() - t0) * 1000
    return ms, (p.stdout.strip() if p.returncode == 0 else None), p.stderr.strip()


def pinned(sql: str, hint: str, base_db: str, db: str) -> str:
    """Inject the base DB's plan hint (db-qualified table names rewritten to db)."""
    h = hint.replace(f"`{base_db}`.", f"`{db}`.")
    return re.sub(r"^\s*SELECT\b", f"SELECT /*+ {h} */", sql, count=1, flags=re.I)


def hint_warnings(db: str, sql: str) -> str:
    """Warnings TiDB raises for the hinted SQL (ignored / inapplicable hints). Not executed."""
    cmd = ["mysql", "--protocol=tcp", "-h", "127.0.0.1", "-P", "4000", "-u", "root", db,
           "--batch", "--skip-column-names"]
    p = subprocess.run(cmd, input=f"EXPLAIN {sql};\nSELECT '@@W@@';\nSHOW WARNINGS;\n",
                       capture_output=True, text=True)
    return p.stdout.partition("@@W@@\n")[2].strip() if p.returncode == 0 else p.stderr.strip()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--suite", default="all", choices=["all", "job", "job-complex"])
    ap.add_argument("--queries", default="")
    ap.add_argument("--out")
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--long-ms", type=int, default=30_000)
    ap.add_argument("--cap-ms", type=int, default=3_600_000)
    ap.add_argument("--pin-plans", metavar="HINTS_JSON",
                    help="run every query with the plan it had on the base DB "
                         "(results/plan_hints_<base>.json from extract_plan_hints.py)")
    a = ap.parse_args()
    hints = json.loads(Path(a.pin_plans).read_text()) if a.pin_plans else None
    suffix = ".pinned" if hints else ""
    out = Path(a.out or Path(__file__).resolve().parents[1] / "results" / f"{a.db}{suffix}.jsonl")
    out.parent.mkdir(parents=True, exist_ok=True)
    done = {json.loads(l)["query"] for l in out.read_text().splitlines()} if out.exists() else set()
    qs = a.queries.split(",") if a.queries else queries(a.suite)
    t_start = time.time()
    for q in qs:
        if q in done:
            continue
        sql = sql_of(q)
        rec = {"query": q, "db": a.db}
        if hints:
            sql = pinned(sql, hints["hints"][q]["hint"], hints["db"], a.db)
            rec.update(pinned_from=hints["db"], hint_warnings=hint_warnings(a.db, sql))
        warm, result, err = run(a.db, sql, a.cap_ms)
        rec["warmup_ms"] = round(warm, 1)
        if result is None:
            rec.update(error=err[-300:], timed_out=("3024" in err or "context canceled" in err))
        else:
            reps = 1 if warm > a.long_ms else a.reps
            runs: list[float] = []
            for _ in range(reps):
                ms, r2, err = run(a.db, sql, a.cap_ms)
                if r2 is None:
                    rec.update(error=err[-300:])
                    break
                runs.append(ms)
            rec.update(runs_ms=[round(x, 1) for x in runs],
                       median_ms=round(statistics.median(runs), 1) if runs else None,
                       result=result, empty=(result.replace("NULL", "").strip() == ""))
        rec["at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        with out.open("a") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        print(f"{time.strftime('%H:%M:%S')} {a.db}{suffix} {q:5s} warm {warm/1000:8.2f}s  "
              f"median {(rec.get('median_ms') or 0)/1000:8.2f}s  {'ERR ' + rec['error'][:60] if 'error' in rec else ''}"
              f"{'  HINT-WARN ' + rec['hint_warnings'][:80] if rec.get('hint_warnings') else ''}",
              flush=True)
    print(f"done in {(time.time() - t_start)/60:.1f} min -> {out}")


if __name__ == "__main__":
    main()
