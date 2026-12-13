#!/usr/bin/env python3
"""Save EXPLAIN FORMAT='brief' of every JOB / JOB-Complex query on one database -> OUT/<query>.txt

Usage: dump_explain.py --db imdb_x7o [--host 127.0.0.1 --port 4000] --out DIR
       dump_explain.py --compare DIR_A DIR_B

The plans (including estRows) depend only on the data's statistics, the global variables and the
TiDB version, so two servers whose dumps are identical give the optimizer the same picture. Use it
after br_restore.sh on a new server: dump there and --compare with the dump saved from the original
server (br_backup/cluster-env/explain_<db>/). EXPLAIN does not execute the query.
"""
import argparse
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "benchmark" / "scripts"))
import tidb  # noqa: E402  (query files and their SQL)


def dump(a):
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    job, cx = tidb.all_queries()
    for q in job + cx:
        sql = tidb.base_sql(q)
        p = subprocess.run(["mysql", "--protocol=tcp", "-h", a.host, "-P", str(a.port), "-u", "root", a.db,
                            "--batch", "--raw"], input=f"EXPLAIN FORMAT='brief' {sql};\n",
                           capture_output=True, text=True)
        if p.returncode:
            sys.exit(f"{q}: {p.stderr.strip()}")
        (out / f"{q}.txt").write_text(p.stdout.replace(f"{a.db}.", ""))
    print(f"{len(job) + len(cx)} plans -> {out}")


def same_plan(ta, tb, rel=1e-5, info=True):
    """Same operators, tasks, access objects and operator info; estRows equal up to float jitter:
    repeated EXPLAINs on one server already differ by ~1e-6 relative (66245.67 vs 66245.64,
    6385.75 vs 6385.74), so allow one rounding step (0.01) plus `rel`. Different statistics move
    estimates by far more."""
    la, lb = ta.splitlines(), tb.splitlines()
    if len(la) != len(lb):
        return False
    for x, y in zip(la, lb):
        cx, cy = x.split("\t"), y.split("\t")
        if len(cx) != len(cy) or cx[:1] + cx[2:4] != cy[:1] + cy[2:4] or (info and cx[4:] != cy[4:]):
            return False
        if cx[1:2] != cy[1:2]:
            try:
                ex, ey = float(cx[1]), float(cy[1])
            except ValueError:
                return False
            if abs(ex - ey) > 0.011 + rel * max(abs(ex), abs(ey)):
                return False
    return True


def compare(a, b):
    fa, fb = sorted(p.name for p in Path(a).glob("*.txt")), sorted(p.name for p in Path(b).glob("*.txt"))
    if fa != fb:
        sys.exit(f"different query sets: {sorted(set(fa) ^ set(fb))}")
    read = lambda d, n: (Path(d) / n).read_text()
    diff = [n[:-4] for n in fa if not same_plan(read(a, n), read(b, n))]
    shape = [q for q in diff if not same_plan(read(a, q + ".txt"), read(b, q + ".txt"), info=False)]
    info = [q for q in diff if q not in shape]
    print(f"{len(fa)} plans: {len(fa) - len(diff)} identical (estRows within float jitter); "
          f"{len(info)} differ only in operator info text {info}; {len(shape)} differ in operators, "
          f"access or estRows {shape}")
    # 33a / 33c print an equivalent column of the same join (movie_link.movie_id vs linked_movie_id)
    # differently from run to run even on one server, so operator-info-only differences are not failures.
    return 1 if shape else 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=4000)
    ap.add_argument("--out")
    ap.add_argument("--compare", nargs=2, metavar=("DIR_A", "DIR_B"))
    a = ap.parse_args()
    if a.compare:
        sys.exit(compare(*a.compare))
    if not (a.db and a.out):
        ap.error("--db and --out are required (or --compare)")
    dump(a)


if __name__ == "__main__":
    main()
