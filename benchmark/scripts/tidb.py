"""Helpers for running JOB / JOB-Complex queries on the local TiDB.

Query files, hint parsing/stacking, mysql calls, EXPLAIN, and the compact plan
view. No search logic lives here; see search/search.py.
"""

import json
import os
import re
import subprocess
import time
from pathlib import Path

PLAN_ADVISOR = Path(__file__).resolve().parents[2]

# $PLANSEARCH_DB selects the database (e.g. a scaled copy such as imdb_x7o); default imdbload.
DB = os.environ.get("PLANSEARCH_DB") or "imdbload"
MYSQL = ["mysql", "--protocol=tcp", "-h", "127.0.0.1", "-P", "4000", "-u", "root",
         DB, "--batch", "--quick"]
# server-side cap for any statement; $PLANSEARCH_MAX_EXEC_MS raises it for larger databases
MAX_EXEC_MS = int(os.environ.get("PLANSEARCH_MAX_EXEC_MS") or 590_000)
# per-query memory quota in bytes ($PLANSEARCH_MEM_QUOTA, session-level; default: server setting).
# Over the quota TiDB spills to disk (tidb_enable_tmp_storage_on_oom) or cancels the query, instead
# of growing until the host OOM-kills TiKV (q24's default plan on a 7x database).
MEM_QUOTA = int(os.environ.get("PLANSEARCH_MEM_QUOTA") or 0) or None
WARN_SEP = "@@PLANSEARCH_WARNINGS@@"

STRATEGY_HINTS = {
    1: {"INL_JOIN", "INL_HASH_JOIN", "HASH_JOIN"},
    2: {"HASH_JOIN_BUILD", "HASH_JOIN_PROBE"},
    3: {"LEADING"},
}
METHOD_HINTS = STRATEGY_HINTS[1]
SIDE_HINTS = STRATEGY_HINTS[2]


class HintError(Exception):
    """A hint or SQL problem, reported back as a rejection reason."""


# --------------------------------------------------------------------------- queries

def suite_of(query):
    return "job-complex" if re.fullmatch(r"q\d\d", query) else "job"


def sql_path(query):
    return PLAN_ADVISOR / ("JOB-Complex" if suite_of(query) == "job-complex" else "JOB") / f"{query}.sql"


def base_sql(query):
    text = sql_path(query).read_text()
    text = text.replace("AS character,", "AS `character`,")
    return text.strip().rstrip(";").strip()


def all_queries():
    """(JOB queries in 1a..33c order, JOB-Complex q01..q30)."""
    def key(name):
        m = re.fullmatch(r"(\d+)([a-z]+)", name)
        return int(m.group(1)), m.group(2)
    job = sorted((p.stem for p in (PLAN_ADVISOR / "JOB").glob("*.sql")), key=key)
    cx = sorted(p.stem for p in (PLAN_ADVISOR / "JOB-Complex").glob("q[0-9][0-9].sql"))
    if not job or not cx:
        raise SystemExit("JOB/ or JOB-Complex/ is empty; run `make queries` first")
    return job, cx


def expand_queries(tokens):
    """Names, A..B ranges, or job / job-complex / all -> ordered unique list."""
    job, cx = all_queries()
    out = []
    for t in tokens:
        if t == "all":
            out += job + cx
        elif t == "job":
            out += job
        elif t in ("job-complex", "complex"):
            out += cx
        elif ".." in t:
            a, b = t.split("..", 1)
            pool = cx if a.startswith("q") else job
            if a not in pool or b not in pool or pool.index(a) > pool.index(b):
                raise SystemExit(f"bad range {t!r}")
            out += pool[pool.index(a):pool.index(b) + 1]
        elif t in job or t in cx:
            out.append(t)
        else:
            raise SystemExit(f"unknown query {t!r}")
    return list(dict.fromkeys(out))


def aliases_of(sql):
    """[(alias, table)] from the FROM list."""
    m = re.search(r"\bFROM\b(.*?)\bWHERE\b", sql, re.S | re.I)
    out = []
    for item in m.group(1).split(","):
        parts = item.split()
        if len(parts) == 3 and parts[1].upper() == "AS":
            out.append((parts[2], parts[0]))
        elif len(parts) == 1:
            out.append((parts[0], parts[0]))
        else:
            raise HintError(f"cannot parse FROM item: {item.strip()}")
    return out


# --------------------------------------------------------------------------- hints

def parse_clauses(text):
    """'LEADING(a, b) INL_JOIN(c)' -> [('LEADING', ['a','b']), ('INL_JOIN', ['c'])]."""
    clauses, pos = [], 0
    for m in re.finditer(r"\s*([A-Za-z_]+)\s*\(([^()]*)\)\s*,?", text):
        if m.start() != pos:
            break
        args = [a.strip() for a in m.group(2).split(",") if a.strip()]
        clauses.append((m.group(1).upper(), args))
        pos = m.end()
    if pos != len(text) or not clauses:
        raise HintError(f"cannot parse hint {text!r}; expected clauses like INL_JOIN(mc, t)")
    return clauses


def empty_hint():
    return {"leading": None, "method": {}, "side": {}}


def apply_clauses(hint, clauses):
    """Stack clauses on a parent hint. A table keeps one join-method and one
    build/probe hint; a new LEADING replaces the parent's LEADING."""
    h = json.loads(json.dumps(hint))
    for name, args in clauses:
        if name == "LEADING":
            h["leading"] = args
        elif name in METHOD_HINTS or name in SIDE_HINTS:
            table = h["method"] if name in METHOD_HINTS else h["side"]
            for a in args:
                table.pop(a, None)
                table[a] = name
    return h


def render_hint(h):
    parts = []
    if h["leading"]:
        parts.append(f"LEADING({', '.join(h['leading'])})")
    for kinds, table in ((sorted(METHOD_HINTS), h["method"]), (sorted(SIDE_HINTS), h["side"])):
        for kind in kinds:
            names = [a for a, k in table.items() if k == kind]
            if names:
                parts.append(f"{kind}({', '.join(names)})")
    return " ".join(parts)


def hinted_sql(sql, hint_text):
    if not hint_text:
        return sql
    return re.sub(r"^\s*SELECT\b", f"SELECT /*+ {hint_text} */", sql, count=1, flags=re.I)


# --------------------------------------------------------------------------- mysql

def run_mysql(stmts, cap_ms=MAX_EXEC_MS, column_names=True):
    """One mysql process. Returns (elapsed_ms, returncode, stdout, stderr)."""
    cmd = list(MYSQL) + ([] if column_names else ["--skip-column-names"])
    script = f"SET SESSION max_execution_time = {int(cap_ms)};\n"
    if MEM_QUOTA:
        script += f"SET SESSION tidb_mem_quota_query = {MEM_QUOTA};\n"
    script += stmts
    t0 = time.perf_counter()
    p = subprocess.run(cmd, input=script, capture_output=True, text=True)
    return (time.perf_counter() - t0) * 1000, p.returncode, p.stdout, p.stderr


def is_timeout(ms, cap_ms, err):
    # TiDB reports the max_execution_time kill as 3024 or as 1105 "context canceled"
    return ms >= 0.9 * cap_ms or "3024" in err or "context canceled" in err


def explain_brief(sql):
    """(plan text, SHOW WARNINGS text or 'empty', ms)."""
    ms, rc, out, err = run_mysql(f"EXPLAIN FORMAT='brief' {sql};\nSELECT '{WARN_SEP}';\nSHOW WARNINGS;\n")
    if rc != 0:
        raise HintError(f"EXPLAIN failed: {err.strip()}")
    # the separator SELECT prints its column header and its value: two identical lines
    plan, sep, warn = out.partition(f"{WARN_SEP}\n{WARN_SEP}\n")
    if not sep:
        raise HintError(f"could not split EXPLAIN output from SHOW WARNINGS:\n{out}")
    rows = [l for l in warn.splitlines() if l.strip() and l != "Level\tCode\tMessage"]
    return plan, (warn if rows else "empty\n"), ms


def explain_analyze(sql, cap_ms=MAX_EXEC_MS):
    """(plan text or None on failure, ms)."""
    ms, rc, out, err = run_mysql(f"EXPLAIN ANALYZE {sql};\n", cap_ms=cap_ms)
    return (out if rc == 0 else None), ms


# --------------------------------------------------------------------------- plans

def normalize_plan(text):
    """Plan shape without operator ids or numbers, for 'did the plan change'."""
    rows = []
    for line in text.splitlines()[1:]:
        cols = line.split("\t")
        if len(cols) < 4:
            continue
        op = re.sub(r"_\d+", "", cols[0])
        rows.append("\t".join([op, cols[2], cols[3], re.sub(r"_\d+", "", cols[4] if len(cols) > 4 else "")]))
    return "\n".join(rows)


JOIN_OP = re.compile(r"^(HashJoin|MergeJoin|IndexJoin|IndexHashJoin|IndexMergeJoin)")


def join_of_alias(plan_text):
    """alias -> physical type of the nearest join above that table's scan, from a brief plan."""
    rows = []
    for line in plan_text.splitlines()[1:]:
        cols = line.split("\t")
        if len(cols) < 4:
            continue
        m = re.search(r"[A-Za-z]", cols[0])
        indent = m.start() if m else 0
        rows.append((indent, cols[0][indent:], cols[3]))
    out = {}
    for i, (indent, op, acc) in enumerate(rows):
        m = re.search(r"table:(\w+)", acc)
        if not m or m.group(1) in out:
            continue
        level = indent
        for j in range(i - 1, -1, -1):
            if rows[j][0] < level:
                level = rows[j][0]
                jm = JOIN_OP.match(rows[j][1])
                if jm:
                    out[m.group(1)] = jm.group(1)
                    break
    return out


def compound_problems(lead_plan, extra_clauses):
    """For a LEADING + S1/S2 edge, each extra hint must target a join that, in the
    LEADING-only plan, is the kind that hint changes."""
    joins = join_of_alias(lead_plan)
    problems = []
    for name, args in extra_clauses:
        for a in args:
            j = joins.get(a)
            if name in ("INL_JOIN", "INL_HASH_JOIN") and j not in ("HashJoin", "MergeJoin"):
                problems.append(f"{name}({a}): in the LEADING-only plan {a} is under {j or 'no join'}, not a HashJoin")
            elif name == "HASH_JOIN" and not (j or "").startswith("Index"):
                problems.append(f"HASH_JOIN({a}): in the LEADING-only plan {a} is under {j or 'no join'}, not an index join")
            elif name in SIDE_HINTS and j != "HashJoin":
                problems.append(f"{name}({a}): in the LEADING-only plan {a} is under {j or 'no join'}, not a HashJoin")
    return problems


def _short(s):
    return re.sub(r"_\d+\b", "", s.replace(f"{DB}.", ""))


def compact_plan(text, analyze):
    """One line per operator: est, act, time, build time, task, access object, operator info."""
    lines = text.rstrip("\n").splitlines()
    if not lines or "\t" not in lines[0]:
        return text
    idx = {h: i for i, h in enumerate(lines[0].split("\t"))}
    out = []
    for line in lines[1:]:
        c = line.split("\t")
        get = lambda k: c[idx[k]] if k in idx and idx[k] < len(c) else ""
        fields = [f"est={float(get('estRows')):.0f}" if get("estRows") else ""]
        if analyze:
            fields.append(f"act={get('actRows')}")
            info = get("execution info")
            m = re.search(r"(?:^|[\s{,])time:\s*([\d.]+[µnm]?s)", info)
            if m:
                fields.append(f"time={m.group(1)}")
            m = re.search(r"build_hash_table:\{total:([\d.]+[µnm]?s)", info)
            if m:
                fields.append(f"build_ht={m.group(1)}")
            for key in ("index_task", "table_task"):
                m = re.search(key + r": \{total_time: ([\d.]+[µnm]?s)", info)
                if m:
                    fields.append(f"{key}={m.group(1)}")
            mem = get("memory")
            if mem and mem != "N/A":
                fields.append(f"mem={mem.replace(' ', '')}")
        task = get("task")
        if task and task != "root":
            fields.append(task)
        acc = _short(get("access object"))
        if acc:
            fields.append(acc)
        opinfo = re.sub(r",? ?stats:partial\[[^\]]*\]", "", _short(get("operator info")))
        if len(opinfo) > 220:
            opinfo = opinfo[:217] + "..."
        row = f"{_short(get('id'))}  " + " ".join(f for f in fields if f)
        if opinfo:
            row += f"  | {opinfo}"
        out.append(row)
    return "\n".join(out)
