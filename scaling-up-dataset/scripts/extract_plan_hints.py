#!/usr/bin/env python3
"""Save the plan each query used on the base DB (as TiDB plan hints) -> results/plan_hints_<db>.json

Usage: extract_plan_hints.py [--db imdbload]

TiDB's statement summary keeps, per (SQL digest, plan digest), a PLAN_HINT string that
reproduces that plan. We look up each JOB / JOB-Complex query by TIDB_ENCODE_SQL_DIGEST
(schema-independent) among statements executed in --db, and keep the plan executed most
often. The summary history only covers the last ~12 h (24 windows x 30 min), so run this
soon after run_queries.py on the base DB. run_queries.py --pin-plans uses the output.
"""
from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

import run_queries as rq

RES = Path(__file__).resolve().parents[1] / "results"


def mysql(sql: str) -> list[list[str]]:
    out = subprocess.run(["mysql", "--protocol=tcp", "-h", "127.0.0.1", "-P", "4000", "-u", "root",
                          "--batch", "--skip-column-names", "--raw"], input=sql, text=True,
                         capture_output=True, check=True).stdout
    return [l.split("\t") for l in out.splitlines() if l]


def esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace("'", "\\'")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="imdbload")
    a = ap.parse_args()
    hints, missing = {}, []
    for q in rq.queries("all"):
        digest = mysql(f"SELECT TIDB_ENCODE_SQL_DIGEST('{esc(rq.sql_of(q))}');")[0][0]
        rows = mysql(f"""
            SELECT plan_digest, plan_hint, SUM(exec_count) n FROM (
              SELECT plan_digest, plan_hint, exec_count FROM information_schema.cluster_statements_summary
               WHERE digest = '{digest}' AND schema_name = '{a.db}'
              UNION ALL
              SELECT plan_digest, plan_hint, exec_count FROM information_schema.cluster_statements_summary_history
               WHERE digest = '{digest}' AND schema_name = '{a.db}') x
            GROUP BY plan_digest, plan_hint ORDER BY n DESC;""")
        if not rows or not rows[0][1]:
            missing.append(q)
            continue
        hints[q] = {"digest": digest, "plan_digest": rows[0][0], "hint": rows[0][1],
                    "exec_count": int(rows[0][2]), "other_plans": len(rows) - 1}
    out = RES / f"plan_hints_{a.db}.json"
    out.write_text(json.dumps({"db": a.db, "hints": hints, "missing": missing}, indent=1) + "\n")
    multi = [q for q, h in hints.items() if h["other_plans"]]
    print(f"{len(hints)} queries with hints, missing {missing}; >1 plan seen: {multi} -> {out}")


if __name__ == "__main__":
    main()
