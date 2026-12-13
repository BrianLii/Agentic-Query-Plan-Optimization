#!/usr/bin/env python3
"""Epsilon-greedy tree search over TiDB hint plans.

  python3 search/search.py run 1a 1b          named queries
  python3 search/search.py run 6a..9d         range, in JOB order (q01..q10 works too)
  python3 search/search.py run job            all 113 JOB queries (also: job-complex, all)
  python3 search/search.py run all --dry-run  what would run / be skipped
  python3 search/search.py report             suite summary of every finished query

The driver owns selection, validation (EXPLAIN), timing and logging. Each step
spawns a fresh `claude -p` agent with only Read/Grep; it answers with one
structured proposal or `exhausted`. A rejected proposal is sent back to the
same session (`--resume`) for up to MAX_RETRIES retries.

Output: ongoing-search/<suite>/<query>/ holds raw plans and agent output;
result.json (written atomically at the end) marks a query as done, report.md
is its readable log. A query interrupted mid-search is moved to
<suite>/.incomplete/ and rerun from scratch on the next `run`.
"""

import argparse
import fcntl
import json
import math
import os
import random
import shutil
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLAN_ADVISOR = HERE.parent
sys.path.insert(0, str(PLAN_ADVISOR / "benchmark" / "scripts"))
import tidb  # noqa: E402
from tidb import HintError  # noqa: E402

OUT = Path(os.environ.get("PLANSEARCH_OUT") or PLAN_ADVISOR / "ongoing-search")
REFERENCES = sorted((HERE / "reference").glob("*.md"))

EPSILON = 0.3
ROOT_CHILD_CAP = 5
CHILD_CAP = 3
LEADERBOARD = 2
MAX_RETRIES = 3            # re-proposals after a rejection, per step
WARMUPS, RUNS = 1, 3
SLOW_FACTOR, SLOW_FLOOR_MS = 5, 2_000
AGENT_TIMEOUT_S = 900

SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["propose", "exhausted"]},
        "strategy": {"type": "integer", "enum": [1, 2, 3]},
        "hint": {"type": "string", "maxLength": 300, "description": "only the clauses this edge adds, e.g. INL_JOIN(mc)"},
        "trigger": {"type": "string", "maxLength": 300,
                    "description": "closest reference rule + plan numbers; say which part is weak"},
        "why_not_try": {
            "type": "array", "maxItems": 3,
            "description": "for exhausted: per strategy, the best untried candidate and why it cannot be tried",
            "items": {
                "type": "object",
                "properties": {
                    "strategy": {"type": "integer", "enum": [1, 2, 3]},
                    "candidate": {"type": "string", "maxLength": 300, "description": "hint clauses of the best untried child"},
                    "reason": {"type": "string", "maxLength": 200},
                },
                "required": ["strategy", "candidate", "reason"],
            },
        },
    },
    "required": ["action"],
}

SYSTEM = """\
You are one step of a tree search for faster TiDB plans. You get one node of the tree (a set of \
optimizer hints on a JOB / JOB-Complex query) and either propose ONE child, or declare the node exhausted.

A child adds hints to the node's hint. The driver stacks them: a table keeps one join method \
(INL_JOIN / INL_HASH_JOIN / HASH_JOIN) and one side (HASH_JOIN_BUILD / HASH_JOIN_PROBE); a new LEADING \
replaces the old one and must list every alias exactly once. Hints use aliases.

| strategy | allowed clauses | reference |
|---|---|---|
| 1 | INL_JOIN, INL_HASH_JOIN, HASH_JOIN | 01-physical-join |
| 2 | HASH_JOIN_BUILD, HASH_JOIN_PROBE | 02-hash-build-probe |
| 3 | exactly one LEADING, optionally plus strategy-1/2 clauses that fix join methods under the new order (compound edge) | 03-join-reorder |

Rules:
- The references describe where large wins usually come from. They are guides, not gates: a rewrite whose \
trigger only partly holds is still worth a child. The trigger cites the closest reference rule and the plan \
numbers (act rows, time, build_ht), and says which part is weak. Read act rows, not est alone.
- A child costs only a few seconds of timing, and the result is the fastest node, so a slower child does no \
harm. Exhausted is permanent: the node is never expanded again. When unsure, propose.
- Do not repeat a child already tried from this node (listed in the context), and learn from their results.
- The leaderboard shows what worked elsewhere; borrowing it is a good first child.
- In a compound edge, each extra clause must change a join of the LEADING-only plan.
- Declare exhausted only when you can find no untried rewrite. In why_not_try, give for each strategy the best \
untried candidate hint and why it cannot be tried. "Probably not faster" is not a reason: timing decides that. \
Valid reasons: already tried here, same plan as an existing node, the hint cannot take effect. The driver \
EXPLAINs your candidates; if one gives a new plan, you will be asked why not try it.
- The driver EXPLAINs your child. If it is rejected (hint ignored, plan identical to an existing node, rule \
violation), you get the reason and may propose again.
- Keep every text field short; the schema caps their length.
- Compact plans: one operator per line, est=estRows, act=actRows, time=operator wall time, build_ht=hash \
table build time. (Build)/(Probe) mark join children; under an IndexJoin (Build) is the outer side. Full \
plans are in the files named in the context; Grep them for one operator if needed, do not read them whole.
- You cannot run SQL. Answer with the structured output only.

The three strategy references follow.
"""


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def node_id(n):
    out = ""
    while True:
        out = chr(ord("A") + n % 26) + out
        n = n // 26 - 1
        if n < 0:
            return out


def fence(text, lang=""):
    return f"```{lang}\n{text.rstrip()}\n```"


class AgentError(Exception):
    """claude -p failed; the query is abandoned (and rerun on the next `run`)."""


# --------------------------------------------------------------------------- one query

class Search:
    def __init__(self, query, args):
        self.q = query
        self.args = args
        self.dir = OUT / tidb.suite_of(query) / query
        self.sql = tidb.base_sql(query)
        self.aliases = tidb.aliases_of(self.sql)
        self.rng = random.Random(f"{args.seed}:{query}")
        self.nodes = {}
        self.steps = []
        self.rejected = []
        self.flags = []
        self.db_ms = 0.0
        self.agent_ms = 0.0
        self.system = SYSTEM + "\n\n".join(f"# {p.name}\n\n{p.read_text()}" for p in REFERENCES)

    # ---- files

    def write(self, name, text):
        (self.dir / name).write_text(text)
        return name

    def read(self, name):
        return (self.dir / name).read_text()

    # ---- tree queries

    def timed(self):
        return [n for n in self.nodes.values() if n["status"] == "timed"]

    def best(self):
        return min(self.timed(), key=lambda n: n["median"])

    def cap_of(self, n):
        return ROOT_CHILD_CAP if n["parent"] is None else CHILD_CAP

    # ---- evaluation

    def add_node(self, parent, strategy, edge, trigger, struct, plan, step, mode):
        nid = node_id(len(self.nodes))
        self.nodes[nid] = {
            "id": nid, "parent": parent and parent["id"], "step": step, "mode": mode,
            "strategy": strategy, "edge": edge, "trigger": trigger,
            "hint_struct": struct, "hint": tidb.render_hint(struct), "status": "new",
            "children": [], "exhausted": False,
            "explain": self.write(f"{nid}.explain.txt", plan), "analyze": None,
        }
        if parent:
            parent["children"].append(nid)
        return self.nodes[nid]

    def evaluate(self, n):
        """1 warmup + 3 runs, serial; too_slow cutoff; result check; then EXPLAIN ANALYZE."""
        root = n["parent"] is None
        cap = tidb.MAX_EXEC_MS if root else min(tidb.MAX_EXEC_MS, max(SLOW_FLOOR_MS, SLOW_FACTOR * self.best()["median"]))
        n["cap_ms"] = round(cap)
        sql = tidb.hinted_sql(self.sql, n["hint"])
        runs, outs = [], []
        for i in range(WARMUPS + RUNS):
            ms, rc, out, err = tidb.run_mysql(sql + ";\n", cap_ms=cap, column_names=False)
            self.db_ms += ms
            if rc != 0:
                n["status"] = "too_slow" if tidb.is_timeout(ms, cap, err) else "error"
                n["error"] = f"run {i + 1} after {ms:.0f} ms (cap {cap:.0f} ms): {err.strip()[:300]}"
                n["runs_ms"] = [round(r) for r in runs]
                return
            runs.append(ms)
            outs.append(out)
        if root:
            self.root_result = outs[WARMUPS]
            self.write("A.result.txt", self.root_result)
        n["runs_ms"] = [round(r) for r in runs]
        measured = runs[WARMUPS:]
        n["median"] = round(statistics.median(measured))
        n["min"] = round(min(measured))
        bad = [i + 1 for i, o in enumerate(outs) if o != self.root_result]
        if bad:
            n["status"] = "mismatch"
            n["error"] = f"result differs from A on runs {bad}"
            self.write(f"{n['id']}.result.txt", outs[bad[0] - 1])
            return
        n["status"] = "timed"
        text, ms = tidb.explain_analyze(sql)
        self.db_ms += ms
        if text:
            n["analyze"] = self.write(f"{n['id']}.analyze.txt", text)

    # ---- selection

    def select(self):
        exploit = [n for n in self.timed() if not n["exhausted"] and len(n["children"]) < self.cap_of(n)]
        explore = [n for n in self.nodes.values()
                   if not n["children"] and not n["exhausted"] and n["status"] in ("timed", "too_slow")]
        if not exploit and not explore:
            return None
        draw = self.rng.random()
        mode = "explore" if draw < EPSILON else "exploit"
        fallback = (mode == "exploit" and not exploit) or (mode == "explore" and not explore)
        if fallback:
            mode = "explore" if mode == "exploit" else "exploit"
        node = min(exploit, key=lambda n: n["median"]) if mode == "exploit" else self.rng.choice(explore)
        return {"draw": round(draw, 4), "mode": mode, "fallback": fallback, "node": node["id"],
                "exploit_candidates": [n["id"] for n in exploit], "explore_candidates": [n["id"] for n in explore]}

    # ---- validation

    def validate(self, parent, p):
        """Raise HintError with the reason, or return (struct, edge, plan) for a new child."""
        strat = p.get("strategy")
        if strat not in (1, 2, 3):
            raise HintError("strategy must be 1, 2 or 3")
        if not (p.get("trigger") or "").strip():
            raise HintError("trigger is required: cite the reference rule and the plan numbers")
        clauses = tidb.parse_clauses((p.get("hint") or "").strip())
        names = [c[0] for c in clauses]
        if strat in (1, 2) and not set(names) <= tidb.STRATEGY_HINTS[strat]:
            raise HintError(f"strategy {strat} allows only {sorted(tidb.STRATEGY_HINTS[strat])}, got {names}")
        if strat == 3:
            if names.count("LEADING") != 1:
                raise HintError("strategy 3 needs exactly one LEADING(...)")
            if not set(names) <= {"LEADING"} | tidb.METHOD_HINTS | tidb.SIDE_HINTS:
                raise HintError(f"strategy 3 is LEADING plus optional strategy-1/2 clauses, got {names}")
        aliases = [a for a, _ in self.aliases]
        for name, args in clauses:
            bad = [a for a in args if a not in aliases]
            if bad:
                raise HintError(f"{name}: unknown alias {bad}; aliases are {aliases}")
            if name == "LEADING":
                dup = sorted({a for a in args if args.count(a) > 1})
                missing = [a for a in aliases if a not in args]
                if dup or missing:
                    raise HintError(f"LEADING must list every alias exactly once (duplicates {dup}, missing {missing})")

        struct = tidb.apply_clauses(parent["hint_struct"], clauses)
        hint = tidb.render_hint(struct)
        for n in self.nodes.values():
            if n["hint"] == hint:
                raise HintError(f"stacked hint `{hint}` is already node {n['id']}")

        lead_plan = None
        extra = [c for c in clauses if c[0] != "LEADING"]
        if strat == 3 and extra:
            lead_only = tidb.render_hint(tidb.apply_clauses(parent["hint_struct"], [c for c in clauses if c[0] == "LEADING"]))
            lead_plan, _, ms = tidb.explain_brief(tidb.hinted_sql(self.sql, lead_only))
            self.db_ms += ms
            problems = tidb.compound_problems(lead_plan, extra)
            if problems:
                raise HintError("compound edge: each extra clause must change a join of the LEADING-only plan:\n  "
                                + "\n  ".join(problems) + "\nLEADING-only plan:\n" + tidb.compact_plan(lead_plan, False))

        plan, warn, ms = tidb.explain_brief(tidb.hinted_sql(self.sql, hint))
        self.db_ms += ms
        if warn != self.root_warnings and warn.strip() != "empty":
            raise HintError(f"hint ignored or warned; SHOW WARNINGS:\n{warn.strip()}")
        shape = tidb.normalize_plan(plan)
        for n in self.nodes.values():
            if shape == tidb.normalize_plan(self.read(n["explain"])):
                raise HintError(f"plan identical to node {n['id']}" + (" (the parent)" if n is parent else ""))
        if lead_plan is not None and shape == tidb.normalize_plan(lead_plan):
            raise HintError(f"compound edge: `{tidb.render_hint(tidb.apply_clauses(tidb.empty_hint(), extra))}` "
                            "does not change the LEADING-only plan; propose LEADING alone")
        return struct, tidb.render_hint(tidb.apply_clauses(tidb.empty_hint(), clauses)), plan

    # ---- agent

    def context(self, n):
        a = self.nodes["A"]
        L = [f"# Query {self.q} ({self.q} in {tidb.suite_of(self.q)})", "",
             "Aliases: " + ", ".join(f"{al}={t}" for al, t in self.aliases), "",
             f"## Root A (optimizer plan, no hints): median {a['median']} ms", "", fence(self.sql, "sql"), "",
             f"EXPLAIN ANALYZE (compact; full: {self.dir / a['analyze']}):",
             fence(tidb.compact_plan(self.read(a["analyze"]), True)), ""]
        if n["parent"] is None:
            L += ["## Node to expand: A (the root itself)", ""]
        else:
            par = self.nodes[n["parent"]]
            L += [f"## Node to expand: {n['id']} (parent {par['id']}, strategy {n['strategy']}, edge `{n['edge']}`)", "",
                  f"- stacked hint: `{n['hint']}`"]
            if n["status"] == "timed":
                L.append(f"- median {n['median']} ms; {a['median'] / n['median']:.2f}x vs A"
                         + (f", {par['median'] / n['median']:.2f}x vs parent" if par.get("median") else ""))
            else:
                L.append(f"- too_slow: {n['error']}. No EXPLAIN ANALYZE; only estimates are known. "
                         "A slow node can be one rewrite away from a fast one (e.g. right order, wrong join method).")
            if n["analyze"]:
                L += ["", f"EXPLAIN ANALYZE (compact; full: {self.dir / n['analyze']}):",
                      fence(tidb.compact_plan(self.read(n["analyze"]), True))]
            else:
                L += ["", f"EXPLAIN brief (compact; full: {self.dir / n['explain']}):",
                      fence(tidb.compact_plan(self.read(n["explain"]), False))]
            L.append("")
        L += [f"## Already tried from {n['id']}", ""]
        tried = []
        for cid in n["children"]:
            c = self.nodes[cid]
            res = (f"median {c['median']} ms ({n['median'] / c['median']:.2f}x vs {n['id']})"
                   if c["status"] == "timed" and n.get("median") else f"{c['status']}: {c.get('error', '')}")
            tried.append(f"- child {cid}: strategy {c['strategy']}, `{c['edge']}`; trigger: {c['trigger']}; result: {res}")
        for r in self.rejected:
            if r["node"] == n["id"]:
                tried.append(f"- rejected: strategy {r['strategy']}, `{r['hint']}`; trigger: {r['trigger']}; reason: {r['reason']}")
        L += (tried or ["nothing yet"]) + [""]
        board = sorted((x for x in self.timed() if x is not n), key=lambda x: x["median"])[:LEADERBOARD]
        L += ["## Leaderboard (fastest other nodes)", ""]
        L += [f"- {x['id']}: `{x['hint'] or 'no hints'}`, median {x['median']} ms" for x in board] or ["none"]
        L += ["", f"Propose one child of {n['id']}, or declare it exhausted."]
        return "\n".join(L)

    def call_agent(self, prompt, session, rec):
        cmd = ["claude", "-p", "--output-format", "json", "--tools", "Read,Grep", "--allowedTools", "Read,Grep",
               "--json-schema", json.dumps(SCHEMA),
               # replace (not append to) the default system prompt, and skip user/project settings, plugins,
               # skills, MCP and CLAUDE.md so the prompt prefix is small and identical in every run
               "--system-prompt", self.system, "--setting-sources", "", "--disable-slash-commands",
               "--strict-mcp-config", "--effort", self.args.effort]
        if self.args.model:
            cmd += ["--model", self.args.model]
        if session:
            cmd += ["--resume", session]
        t0 = time.time()
        try:
            p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, cwd=PLAN_ADVISOR,
                               timeout=AGENT_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            raise AgentError(f"claude -p timed out after {AGENT_TIMEOUT_S} s")
        ms = (time.time() - t0) * 1000
        self.agent_ms += ms
        with open(self.dir / f"step-{rec['step']}.agent.jsonl", "a") as f:
            f.write(json.dumps({"prompt": prompt, "stdout": p.stdout, "stderr": p.stderr}) + "\n")
        try:
            res = json.loads(p.stdout)
        except ValueError:
            raise AgentError(f"claude -p exit {p.returncode}: {(p.stderr or p.stdout).strip()[:500]}")
        u = res.get("usage", {})
        rec["agent_calls"].append({
            "ms": round(ms), "input": u.get("input_tokens", 0), "output": u.get("output_tokens", 0),
            "cache_read": u.get("cache_read_input_tokens", 0),
            "cache_creation": u.get("cache_creation_input_tokens", 0),
            "cost_usd": res.get("total_cost_usd") or 0.0})
        out = res.get("structured_output")
        if res.get("is_error") or not isinstance(out, dict):
            raise AgentError(f"claude -p returned no structured output: {res.get('subtype')} {str(res.get('result'))[:300]}")
        return out, res["session_id"]

    def untried(self, node, why):
        """Candidates from why_not_try that would pass validation (EXPLAIN only, nothing is timed)."""
        ok = []
        for c in why:
            try:
                self.validate(node, {"strategy": c.get("strategy"), "hint": c.get("candidate", ""), "trigger": "-"})
            except HintError:
                continue
            ok.append({"strategy": c.get("strategy"), "candidate": c.get("candidate", "")})
        return ok

    def expand(self, node, rec):
        """Ask the agent for a child of node; validate; retry on rejection. Returns the new node or None."""
        prompt, session = self.context(node), None
        for attempt in range(1 + MAX_RETRIES):
            out, session = self.call_agent(prompt, session, rec)
            if out.get("action") == "exhausted":
                why = out.get("why_not_try") or []
                given = {c.get("strategy") for c in why if (c.get("candidate") or "").strip()}
                missing = sorted({1, 2, 3} - given)
                if missing and attempt < MAX_RETRIES:
                    # incomplete exhausted: nothing to EXPLAIN, so send it back like a rejection
                    rec.setdefault("pushbacks", []).append({"why_not_try": why, "missing": missing})
                    prompt = (f"INCOMPLETE: why_not_try has no candidate for strategy {missing}. For exhausted, give "
                              "each of strategies 1, 2 and 3 its best untried candidate hint and why it cannot be "
                              f"tried. Or propose a child of {node['id']}.")
                    continue
                open_ = [] if attempt == MAX_RETRIES else self.untried(node, why)
                if open_:
                    # a candidate the agent named passes EXPLAIN: push back instead of accepting exhausted
                    rec.setdefault("pushbacks", []).append({"why_not_try": why, "open": open_})
                    prompt = ("WHY NOT TRY? These candidates you named pass EXPLAIN with a new plan, so timing can "
                              "decide them:\n" + "\n".join(f"- strategy {c['strategy']}: `{c['candidate']}`" for c in open_)
                              + f"\n\nPropose one of them (or a better child of {node['id']}). Declare exhausted only "
                              "if each one truly cannot help, with a concrete reason.")
                    continue
                node["exhausted"] = True
                node["exhausted_reason"] = why
                rec["outcome"] = "exhausted (agent)"
                rec["why_not_try"] = why
                return None
            prop = {"strategy": out.get("strategy"), "hint": out.get("hint", ""), "trigger": out.get("trigger", "")}
            try:
                struct, edge, plan = self.validate(node, out)
            except HintError as e:
                prop["rejected"] = str(e)
                rec["proposals"].append(prop)
                k = len(self.rejected) + 1
                self.rejected.append({"node": node["id"], "step": rec["step"], **prop, "reason": str(e)})
                prompt = (f"REJECTED (rejection {k} in this search): {e}\n\n"
                          f"Propose a different child of {node['id']}, or declare it exhausted.")
                continue
            child = self.add_node(node, prop["strategy"], edge, prop["trigger"], struct, plan, rec["step"], rec["mode"])
            prop["child"] = child["id"]
            rec["proposals"].append(prop)
            return child
        node["exhausted"] = True
        node["exhausted_reason"] = {"all": f"{1 + MAX_RETRIES} proposals rejected in step {rec['step']}"}
        rec["outcome"] = "exhausted (all rejected)"
        return None

    # ---- main loop

    def run(self):
        self.dir.mkdir(parents=True)
        self.started = utc_now()
        t0 = time.time()
        plan, self.root_warnings, ms = tidb.explain_brief(self.sql)
        self.db_ms += ms
        a = self.add_node(None, None, "", None, tidb.empty_hint(), plan, 0, "root")
        self.evaluate(a)
        if a["status"] != "timed" or not a["analyze"]:
            raise RuntimeError(f"root A could not be timed: {a.get('error', 'no EXPLAIN ANALYZE')}")
        evaluated = 0
        while evaluated < self.args.budget:
            # checked before each step: a running step always finishes, and a root slower than the cap stops here
            if time.time() - t0 > self.args.time_cap_min * 60:
                self.flags.append("time_capped")
                break
            sel = self.select()
            if sel is None:
                self.flags.append("candidates_empty")
                break
            rec = {"step": len(self.steps) + 1, **sel, "proposals": [], "agent_calls": [], "outcome": None}
            node = self.nodes[sel["node"]]
            db0 = self.db_ms
            print(f"  [{self.q}] step {rec['step']}: {sel['mode']}{' (fallback)' if sel['fallback'] else ''} "
                  f"{node['id']} (draw {sel['draw']})", flush=True)
            child = self.expand(node, rec)
            if child:
                self.evaluate(child)
                evaluated += 1
                rec["outcome"] = f"child {child['id']}: " + (f"{child['median']} ms" if child["status"] == "timed" else child["status"])
            rec["db_ms"] = round(self.db_ms - db0)
            self.steps.append(rec)
            print(f"  [{self.q}]   -> {rec['outcome']}", flush=True)
            self.save("state.json")
        self.wall_s = time.time() - t0
        result = self.save("result.json")
        self.write("report.md", render_report(result))
        return result

    def save(self, name):
        tot = {k: sum(c[k] for s in self.steps for c in s["agent_calls"])
               for k in ("input", "output", "cache_read", "cache_creation", "cost_usd")}
        a = self.nodes["A"]
        w = self.best()
        winner_mode = w["mode"]
        result = {
            "query": self.q, "suite": tidb.suite_of(self.q), "started_utc": self.started,
            "params": {"budget": self.args.budget, "time_cap_min": self.args.time_cap_min, "seed": self.args.seed,
                       "model": self.args.model, "effort": self.args.effort, "epsilon": EPSILON, "root_child_cap": ROOT_CHILD_CAP,
                       "child_cap": CHILD_CAP, "leaderboard": LEADERBOARD, "max_retries": MAX_RETRIES,
                       "warmups": WARMUPS, "runs": RUNS},
            "sql": self.sql, "flags": self.flags,
            "winner": {"id": w["id"], "hint": w["hint"], "median": w["median"], "min": w["min"],
                       "speedup": round(a["median"] / w["median"], 3), "found_by": winner_mode},
            "root_median": a["median"],
            "time": {"wall_s": round(getattr(self, "wall_s", 0), 1), "agent_s": round(self.agent_ms / 1000, 1),
                     "db_s": round(self.db_ms / 1000, 1)},
            "tokens": tot,
            "nodes": list(self.nodes.values()), "steps": self.steps, "rejected": self.rejected,
        }
        tmp = self.dir / (name + ".tmp")
        tmp.write_text(json.dumps(result, indent=1, ensure_ascii=False) + "\n")
        tmp.replace(self.dir / name)
        return result


# --------------------------------------------------------------------------- reports

def render_report(r):
    w, t, tok = r["winner"], r["time"], r["tokens"]
    a = r["root_median"]
    L = [f"# {r['query']} ({r['suite']})", "",
         f"- winner **{w['id']}** (found by {w['found_by']}): `{w['hint'] or 'no hints'}`, median {w['median']} ms, "
         f"min {w['min']} ms, **{w['speedup']:.2f}x** vs A ({a} ms)",
         f"- flags: {', '.join(r['flags']) or 'none'}",
         f"- time: wall {t['wall_s']} s, agent {t['agent_s']} s, db {t['db_s']} s",
         f"- tokens: input {tok['input']}, output {tok['output']}, cache read {tok['cache_read']}, "
         f"cache creation {tok['cache_creation']}; cost ${tok['cost_usd']:.3f}",
         f"- params: {json.dumps(r['params'])}", "",
         "## Nodes", "", "| node | parent | step | mode | strategy | edge | status | median | min | vs A |",
         "|---|---|---:|---|---|---|---|---:|---:|---:|"]
    for n in r["nodes"]:
        med = n.get("median")
        L.append(f"| {n['id']} | {n['parent'] or '-'} | {n['step']} | {n['mode']} | {n['strategy'] or '-'} | "
                 f"`{n['edge'] or '-'}` | {n['status']}{' (exhausted)' if n['exhausted'] else ''} | "
                 f"{med if med is not None else '-'} | {n.get('min', '-')} | {f'{a / med:.2f}x' if med else '-'} |")
    L += ["", "## Steps", ""]
    for s in r["steps"]:
        calls = s["agent_calls"]
        L += [f"### Step {s['step']}: {s['mode']}{' (fallback)' if s['fallback'] else ''} {s['node']}", "",
              f"- draw {s['draw']}; exploit candidates {s['exploit_candidates']}, explore candidates {s['explore_candidates']}"]
        for p in s["proposals"]:
            res = f"child {p['child']}" if "child" in p else f"REJECTED: {p['rejected']}"
            L.append(f"- proposal: strategy {p['strategy']} `{p['hint']}`; trigger: {p['trigger']} -> {res}")
        for pb in s.get("pushbacks", []):
            if "missing" in pb:
                L.append(f"- incomplete-exhausted pushback: no candidate for strategy {pb['missing']}")
            else:
                L.append("- why-not-try pushback: " + ", ".join(f"s{c['strategy']} `{c['candidate']}`" for c in pb["open"]))
        if s.get("why_not_try"):
            L.append("- exhausted: " + "; ".join(f"s{c.get('strategy')} `{c.get('candidate')}`: {c.get('reason')}"
                                                 for c in s["why_not_try"]))
        L.append(f"- outcome: {s['outcome']}")
        L.append(f"- agent: {len(calls)} call(s), {sum(c['ms'] for c in calls) / 1000:.1f} s, "
                 f"in/out/cache_read/cache_create {sum(c['input'] for c in calls)}/{sum(c['output'] for c in calls)}/"
                 f"{sum(c['cache_read'] for c in calls)}/{sum(c['cache_creation'] for c in calls)}, "
                 f"${sum(c['cost_usd'] for c in calls):.3f}; db {s['db_ms'] / 1000:.1f} s")
        L.append("")
    L += ["## SQL", "", fence(r["sql"], "sql"), ""]
    return "\n".join(L)


def finished_results():
    rs = [json.loads(p.read_text()) for suite in ("job", "job-complex")
          for p in (OUT / suite).glob("*/result.json")]
    order = {q: i for i, q in enumerate(sum(tidb.all_queries(), []))}
    return sorted(rs, key=lambda r: order.get(r["query"], len(order)))


def cmd_report(args):
    rs = finished_results()
    if not rs:
        sys.exit("no finished queries in ongoing-search/")
    sp = sorted(r["winner"]["speedup"] for r in rs)
    buckets = [("< 1.1x", 0, 1.1), ("1.1-2x", 1.1, 2), ("2-5x", 2, 5), ("5-10x", 5, 10), (">= 10x", 10, math.inf)]
    tok = {k: sum(r["tokens"][k] for r in rs) for k in ("input", "output", "cache_read", "cache_creation", "cost_usd")}
    found = {m: sum(1 for r in rs if r["winner"]["found_by"] == m) for m in ("root", "exploit", "explore")}
    L = ["# Plan search summary", "",
         f"- {len(rs)} queries finished; time_capped {sum('time_capped' in r['flags'] for r in rs)}, "
         f"candidates_empty {sum('candidates_empty' in r['flags'] for r in rs)}",
         f"- total wall {sum(r['time']['wall_s'] for r in rs) / 3600:.2f} h "
         f"(agent {sum(r['time']['agent_s'] for r in rs) / 3600:.2f} h, db {sum(r['time']['db_s'] for r in rs) / 3600:.2f} h)",
         f"- tokens: input {tok['input']}, output {tok['output']}, cache read {tok['cache_read']}, "
         f"cache creation {tok['cache_creation']}; cost ${tok['cost_usd']:.2f}",
         f"- winner found by: root (no improvement) {found['root']}, exploit {found['exploit']}, explore {found['explore']}", ""]
    if sp:
        L += [f"## Speedup", "",
              f"median {statistics.median(sp):.2f}x, geomean {math.exp(statistics.mean(math.log(x) for x in sp)):.2f}x, "
              f"max {sp[-1]:.2f}x", "", "| speedup | queries |", "|---|---:|"]
        L += [f"| {name} | {sum(lo <= x < hi for x in sp)} |" for name, lo, hi in buckets]
    L += ["", "## Per query", "", "| query | A ms | winner | median ms | speedup | found by | steps | flags | wall s | cost |",
          "|---|---:|---|---:|---:|---|---:|---|---:|---:|"]
    for r in rs:
        w = r["winner"]
        L.append(f"| {r['query']} | {r['root_median']} | {w['id']} `{w['hint'] or '-'}` | {w['median']} | "
                 f"{w['speedup']:.2f}x | {w['found_by']} | {len(r['steps'])} | {', '.join(r['flags']) or '-'} | "
                 f"{r['time']['wall_s']:.0f} | ${r['tokens']['cost_usd']:.2f} |")
    text = "\n".join(L) + "\n"
    (OUT / "summary.md").write_text(text)
    print(text)


# --------------------------------------------------------------------------- batch

def query_dir(q):
    return OUT / tidb.suite_of(q) / q


def is_done(q):
    return (query_dir(q) / "result.json").exists()


def archive(q, stamp):
    src = query_dir(q)
    if src.exists():
        dest = OUT / tidb.suite_of(q) / ".incomplete" / f"{q}-{stamp}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dest))


def preflight():
    if shutil.which("claude") is None:
        sys.exit("`claude` not found in PATH")
    ms, rc, out, err = tidb.run_mysql("SELECT 1;\n")
    if rc != 0:
        sys.exit(f"TiDB is not reachable on 127.0.0.1:4000 ({tidb.DB}): {err.strip()}")


def cmd_run(args):
    queries = tidb.expand_queries(args.queries)
    todo = [q for q in queries if not is_done(q)]
    partial = [q for q in todo if query_dir(q).exists()]
    print(f"model: {args.model}, effort: {args.effort}; budget {args.budget}, time cap {args.time_cap_min} min, seed {args.seed}")
    print(f"{len(queries)} queries: {len(queries) - len(todo)} done (skipped), {len(todo)} to run"
          + (f"; partial, archived and rerun: {', '.join(partial)}" if partial else ""))
    if args.dry_run or not todo:
        return
    preflight()
    OUT.mkdir(exist_ok=True)
    lock = open(PLAN_ADVISOR / ".search.lock", "w")  # shared with beamsearch.py: one search on the DB at a time
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("another search.py run is active; searches must not overlap")
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    failed = []
    for i, q in enumerate(todo, 1):
        print(f"=== [{i}/{len(todo)}] {q} ===", flush=True)
        archive(q, stamp)
        try:
            r = Search(q, args).run()
        except KeyboardInterrupt:
            print(f"interrupted; {q} stays partial and is rerun next time", flush=True)
            sys.exit(130)
        except (AgentError, HintError, RuntimeError, OSError) as e:
            print(f"[{q}] FAILED: {e}", flush=True)
            archive(q, stamp + "-failed")
            failed.append(q)
            continue
        w = r["winner"]
        print(f"[{q}] winner {w['id']} `{w['hint'] or 'no hints'}` {w['median']} ms, {w['speedup']:.2f}x vs A; "
              f"flags {r['flags'] or '-'}; wall {r['time']['wall_s']:.0f} s, ${r['tokens']['cost_usd']:.2f}", flush=True)
    print(f"done: {len(todo) - len(failed)} finished, {len(failed)} failed" + (f" ({', '.join(failed)})" if failed else ""))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run")
    p.add_argument("queries", nargs="+")
    p.add_argument("--budget", type=int, default=8, help="max timed children per query (B)")
    p.add_argument("--time-cap-min", type=float, default=15, help="per-query wall-clock cap, checked before each step")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--model", default=os.environ.get("PLANSEARCH_MODEL", "sonnet"),
                   help="claude model alias or id (default $PLANSEARCH_MODEL, else sonnet)")
    p.add_argument("--effort", default=os.environ.get("PLANSEARCH_EFFORT", "medium"),
                   choices=["low", "medium", "high", "xhigh", "max"],
                   help="claude effort level (default $PLANSEARCH_EFFORT, else medium)")
    p.add_argument("--dry-run", action="store_true")
    sub.add_parser("report")
    args = ap.parse_args()
    cmd_run(args) if args.cmd == "run" else cmd_report(args)


if __name__ == "__main__":
    main()
