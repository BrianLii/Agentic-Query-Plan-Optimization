#!/usr/bin/env python3
"""Beam search over TiDB hint plans, for comparison with search.py.

  python3 search/beamsearch.py run 1a 1b          same query syntax as search.py
  python3 search/beamsearch.py report             suite summary of every finished query

Rounds: expand every beam node f times (root f0), in median order; the next beam is the k fastest
timed children of this round, filled up with too_slow children if fewer than k are timed.
Context, expansion, validation and evaluation are search.py's.
Output goes to ongoing-search-beam/ (or $PLANSEARCH_OUT), with the same layout as search.py.
"""

import argparse
import fcntl
import json
import math
import os
import statistics
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

import search
from search import PLAN_ADVISOR, AgentError, HintError, Search, archive, fence, is_done, preflight, query_dir, utc_now, tidb

OUT = Path(os.environ.get("PLANSEARCH_OUT") or PLAN_ADVISOR / "ongoing-search-beam")
search.OUT = OUT          # Search.__init__, is_done, archive read the module global

K, F0, F = 2, 2, 2        # beam width, root fan-out, fan-out


def next_beam(new):
    """k fastest timed children; if fewer than k, fill with too_slow ones that got furthest before the cap.

    sorted() is stable and `new` is in creation order, so ties go to the earlier node.
    """
    timed = sorted((c for c in new if c["status"] == "timed"), key=lambda c: c["median"])
    slow = sorted((c for c in new if c["status"] == "too_slow"),
                  key=lambda c: (-len(c["runs_ms"]), min(c["runs_ms"], default=math.inf)))
    return (timed + slow)[:K]


class BeamSearch(Search):
    def depth(self, n):
        return 0 if n["parent"] is None else 1 + self.depth(self.nodes[n["parent"]])

    def run(self):
        self.dir.mkdir(parents=True)
        self.started = utc_now()
        t0 = time.time()
        plan, self.root_warnings, ms = tidb.explain_brief(self.sql)
        self.db_ms += ms
        a = self.add_node(None, None, "", None, tidb.empty_hint(), plan, 0, "root")
        a["round"] = 0
        self.evaluate(a)
        if a["status"] != "timed" or not a["analyze"]:
            raise RuntimeError(f"root A could not be timed: {a.get('error', 'no EXPLAIN ANALYZE')}")
        beam, rnd, evaluated = [a], 0, 0
        while True:
            rnd += 1
            ids, new, stop = [n["id"] for n in beam], [], False
            for rank, node in enumerate(beam):
                for _ in range(F0 if node["parent"] is None else F):
                    # checked before each step, not only at the start of a round
                    if evaluated >= self.args.budget:
                        stop = True
                    elif time.time() - t0 > self.args.time_cap_min * 60:
                        self.flags.append("time_capped")
                        stop = True
                    if stop or node["exhausted"]:   # an exhausted node's remaining steps are skipped
                        break
                    rec = {"step": len(self.steps) + 1, "round": rnd, "beam": ids, "rank": rank + 1,
                           "node": node["id"], "mode": "beam", "proposals": [], "agent_calls": [], "outcome": None}
                    db0 = self.db_ms
                    print(f"  [{self.q}] step {rec['step']}: round {rnd}, beam {ids}, expand {node['id']}", flush=True)
                    child = self.expand(node, rec)
                    if child:
                        child["round"] = rnd
                        self.evaluate(child)
                        evaluated += 1
                        new.append(child)
                        rec["outcome"] = f"child {child['id']}: " + (f"{child['median']} ms" if child["status"] == "timed" else child["status"])
                    rec["db_ms"] = round(self.db_ms - db0)
                    self.steps.append(rec)
                    print(f"  [{self.q}]   -> {rec['outcome']}", flush=True)
                    self.save("state.json")
                if stop:
                    break
            if stop or evaluated >= self.args.budget:
                break
            beam = next_beam(new)
            if not beam:
                self.flags.append("beam_empty")
                break
        self.wall_s = time.time() - t0
        result = self.save("result.json")
        self.write("report.md", render_report(result))
        return result

    def save(self, name):
        tot = {k: sum(c[k] for s in self.steps for c in s["agent_calls"])
               for k in ("input", "output", "cache_read", "cache_creation", "cost_usd")}
        a, w = self.nodes["A"], self.best()
        result = {
            "query": self.q, "suite": tidb.suite_of(self.q), "framework": "beam", "started_utc": self.started,
            "params": {"budget": self.args.budget, "time_cap_min": self.args.time_cap_min,
                       "model": self.args.model, "effort": self.args.effort, "k": K, "f0": F0, "f": F,
                       "leaderboard": search.LEADERBOARD, "max_retries": search.MAX_RETRIES,
                       "warmups": search.WARMUPS, "runs": search.RUNS,
                       "db": tidb.DB, "max_exec_ms": tidb.MAX_EXEC_MS, "mem_quota": tidb.MEM_QUOTA},
            "sql": self.sql, "flags": self.flags,
            "winner": {"id": w["id"], "hint": w["hint"], "median": w["median"], "min": w["min"],
                       "speedup": round(a["median"] / w["median"], 3), "depth": self.depth(w), "round": w["round"]},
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
    L = [f"# {r['query']} ({r['suite']}, beam search)", "",
         f"- winner **{w['id']}** (depth {w['depth']}): `{w['hint'] or 'no hints'}`, median {w['median']} ms, "
         f"min {w['min']} ms, **{w['speedup']:.2f}x** vs A ({a} ms)",
         f"- flags: {', '.join(r['flags']) or 'none'}",
         f"- time: wall {t['wall_s']} s, agent {t['agent_s']} s, db {t['db_s']} s",
         f"- tokens: input {tok['input']}, output {tok['output']}, cache read {tok['cache_read']}, "
         f"cache creation {tok['cache_creation']}; cost ${tok['cost_usd']:.3f}",
         f"- params: {json.dumps(r['params'])}", "",
         "## Nodes", "", "| node | parent | round | step | strategy | edge | status | median | min | vs A |",
         "|---|---|---:|---:|---|---|---|---:|---:|---:|"]
    for n in r["nodes"]:
        med = n.get("median")
        L.append(f"| {n['id']} | {n['parent'] or '-'} | {n['round']} | {n['step']} | {n['strategy'] or '-'} | "
                 f"`{n['edge'] or '-'}` | {n['status']}{' (exhausted)' if n['exhausted'] else ''} | "
                 f"{med if med is not None else '-'} | {n.get('min', '-')} | {f'{a / med:.2f}x' if med else '-'} |")
    L += ["", "## Steps", ""]
    for s in r["steps"]:
        calls = s["agent_calls"]
        L += [f"### Step {s['step']}: round {s['round']}, expand {s['node']}", "",
              f"- beam {s['beam']}, rank {s['rank']}"]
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


def cmd_report(args):
    rs = search.finished_results()
    if not rs:
        sys.exit(f"no finished queries in {OUT}")
    sp = sorted(r["winner"]["speedup"] for r in rs)
    buckets = [("< 1.1x", 0, 1.1), ("1.1-2x", 1.1, 2), ("2-5x", 2, 5), ("5-10x", 5, 10), (">= 10x", 10, math.inf)]
    tok = {k: sum(r["tokens"][k] for r in rs) for k in ("input", "output", "cache_read", "cache_creation", "cost_usd")}
    depth = Counter(r["winner"]["depth"] for r in rs)
    L = ["# Beam search summary", "",
         f"- {len(rs)} queries finished; time_capped {sum('time_capped' in r['flags'] for r in rs)}, "
         f"beam_empty {sum('beam_empty' in r['flags'] for r in rs)}",
         f"- total wall {sum(r['time']['wall_s'] for r in rs) / 3600:.2f} h "
         f"(agent {sum(r['time']['agent_s'] for r in rs) / 3600:.2f} h, db {sum(r['time']['db_s'] for r in rs) / 3600:.2f} h)",
         f"- tokens: input {tok['input']}, output {tok['output']}, cache read {tok['cache_read']}, "
         f"cache creation {tok['cache_creation']}; cost ${tok['cost_usd']:.2f}",
         "- winner depth: " + ", ".join(f"{d} ({'root' if d == 0 else 'depth ' + str(d)}): {c}" for d, c in sorted(depth.items())), "",
         "## Speedup", "",
         f"median {statistics.median(sp):.2f}x, geomean {math.exp(statistics.mean(math.log(x) for x in sp)):.2f}x, "
         f"max {sp[-1]:.2f}x", "", "| speedup | queries |", "|---|---:|"]
    L += [f"| {name} | {sum(lo <= x < hi for x in sp)} |" for name, lo, hi in buckets]
    L += ["", "## Per query", "", "| query | A ms | winner | median ms | speedup | depth | steps | flags | wall s | cost |",
          "|---|---:|---|---:|---:|---:|---:|---|---:|---:|"]
    for r in rs:
        w = r["winner"]
        L.append(f"| {r['query']} | {r['root_median']} | {w['id']} `{w['hint'] or '-'}` | {w['median']} | "
                 f"{w['speedup']:.2f}x | {w['depth']} | {len(r['steps'])} | {', '.join(r['flags']) or '-'} | "
                 f"{r['time']['wall_s']:.0f} | ${r['tokens']['cost_usd']:.2f} |")
    text = "\n".join(L) + "\n"
    (OUT / "summary.md").write_text(text)
    print(text)


# --------------------------------------------------------------------------- batch

def cmd_run(args):
    queries = tidb.expand_queries(args.queries)
    todo = [q for q in queries if not is_done(q)]
    partial = [q for q in todo if query_dir(q).exists()]
    print(f"beam search k={K} f0={F0} f={F}; model: {args.model}, effort: {args.effort}; "
          f"budget {args.budget}, time cap {args.time_cap_min} min; out {OUT}")
    print(f"{len(queries)} queries: {len(queries) - len(todo)} done (skipped), {len(todo)} to run"
          + (f"; partial, archived and rerun: {', '.join(partial)}" if partial else ""))
    if args.dry_run or not todo:
        return
    preflight()
    OUT.mkdir(exist_ok=True)
    lock = open(PLAN_ADVISOR / ".search.lock", "w")  # shared with search.py: one search on the DB at a time
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("another search is active (search.py or beamsearch.py); searches must not overlap")
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    failed = []
    for i, q in enumerate(todo, 1):
        print(f"=== [{i}/{len(todo)}] {q} ===", flush=True)
        archive(q, stamp)
        try:
            r = BeamSearch(q, args).run()
        except KeyboardInterrupt:
            print(f"interrupted; {q} stays partial and is rerun next time", flush=True)
            sys.exit(130)
        except (AgentError, HintError, RuntimeError, OSError) as e:
            print(f"[{q}] FAILED: {e}", flush=True)
            archive(q, stamp + "-failed")
            failed.append(q)
            continue
        w = r["winner"]
        print(f"[{q}] winner {w['id']} `{w['hint'] or 'no hints'}` {w['median']} ms, {w['speedup']:.2f}x vs A, "
              f"depth {w['depth']}; flags {r['flags'] or '-'}; wall {r['time']['wall_s']:.0f} s, "
              f"${r['tokens']['cost_usd']:.2f}", flush=True)
    print(f"done: {len(todo) - len(failed)} finished, {len(failed)} failed" + (f" ({', '.join(failed)})" if failed else ""))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run")
    p.add_argument("queries", nargs="+")
    p.add_argument("--budget", type=int, default=8, help="max timed children per query (B)")
    p.add_argument("--time-cap-min", type=float, default=15, help="per-query wall-clock cap, checked before each step")
    p.add_argument("--model", default=os.environ.get("PLANSEARCH_MODEL", "sonnet"),
                   help="claude model alias or id (default $PLANSEARCH_MODEL, else sonnet)")
    p.add_argument("--effort", default=os.environ.get("PLANSEARCH_EFFORT", "medium"),
                   choices=["low", "medium", "high", "xhigh", "max"],
                   help="claude effort level (default $PLANSEARCH_EFFORT, else medium)")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(seed=None)  # Search.__init__ seeds an rng that beam never uses
    sub.add_parser("report")
    args = ap.parse_args()
    cmd_run(args) if args.cmd == "run" else cmd_report(args)


if __name__ == "__main__":
    main()
