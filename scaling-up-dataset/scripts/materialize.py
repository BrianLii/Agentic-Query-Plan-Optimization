#!/usr/bin/env python3
"""Join Dscaler output with the original non-key values -> tidb-lightning CSVs.

Usage:
  materialize.py --dscaler-out DIR --orig DIR --out DIR --db imdb_x2 [--jobs 6]
                 [--layout original|dscaler] [--tmp DIR]

Dscaler writes "<newPK>\\t<newFK>...\\t<token>" per synthetic tuple, where token is the
original row id whose non-key values the tuple reuses (paper §5.4; the exporter passes
the row id as the only non-key). We emit, per table, CSV files <db>.<table>.<seq>.csv in
the table's column order, non-key columns copied from original row <token>.
cast_info is the union of Dscaler tables cast_info_r (person_role_id = FK) and
cast_info_n (person_role_id NULL).
CSV: ',' separated, '"' quoted, '""' escapes, unquoted \\N = NULL.

--layout decides the row ids, which in TiDB are the physical row order:
  dscaler   ids follow Dscaler's PK order (its internal grouping). Rows sharing an index
            key end up scattered, so index range scans become random reads.
  original  (default) mimic imdbload's physical order, which follows the IMDb import:
            rows are sorted by SORT_SPEC (a dimension column, in the order its values
            first appear in imdbload, then an FK, then the token's original position).
            Referenced tables are renumbered first and every FK is remapped, so this is
            only a permutation of ids -- the key graph and non-key values are unchanged.
"""
from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import shutil
import subprocess
import time
from array import array
from pathlib import Path

# Dscaler table -> (target table, FK columns in Dscaler/config order, NULL FK columns)
PARTS = {
    "title": ("title", [], []), "name": ("name", [], []), "char_name": ("char_name", [], []),
    "company_name": ("company_name", [], []), "keyword": ("keyword", [], []),
    "aka_name": ("aka_name", ["person_id"], []),
    "aka_title": ("aka_title", ["movie_id"], []),
    "cast_info_r": ("cast_info", ["person_id", "movie_id", "person_role_id"], []),
    "cast_info_n": ("cast_info", ["movie_id", "person_id"], ["person_role_id"]),
    "complete_cast": ("complete_cast", ["movie_id"], []),
    "movie_companies": ("movie_companies", ["movie_id", "company_id"], []),
    "movie_info": ("movie_info", ["movie_id"], []),
    "movie_info_idx": ("movie_info_idx", ["movie_id"], []),
    "movie_keyword": ("movie_keyword", ["movie_id", "keyword_id"], []),
    "movie_link": ("movie_link", ["movie_id", "linked_movie_id"], []),
    "person_info": ("person_info", ["person_id"], []),
}
REFERENCED = ["title", "name", "char_name", "company_name", "keyword"]
FK_TARGET = {"movie_id": "title", "linked_movie_id": "title", "person_id": "name",
             "person_role_id": "char_name", "company_id": "company_name", "keyword_id": "keyword"}
# table -> (dimension column, FK column): imdbload's physical order. Measured on imdbload
# as the fraction of rows whose predecessor (by id) has the same value, e.g.
# cast_info.role_id 1.00 / person_id 0.87, movie_info.info_type_id 0.90,
# movie_companies.company_type_id 1.00, movie_keyword.movie_id 0.90, title.kind_id 0.87.
SORT_SPEC = {
    "title": ("kind_id", None), "name": ("gender", None),
    "char_name": (None, None), "company_name": (None, None), "keyword": (None, None),
    "cast_info": ("role_id", "person_id"),
    "movie_companies": ("company_type_id", "movie_id"),
    "movie_info": ("info_type_id", "movie_id"),
    "movie_info_idx": (None, "movie_id"),
    "movie_keyword": (None, "movie_id"),
    "movie_link": (None, "movie_id"),
    "aka_title": ("kind_id", "movie_id"),
    "aka_name": (None, "person_id"),
    "person_info": (None, "person_id"),
    "complete_cast": ("subject_id", "movie_id"),
}
ROWS_PER_FILE = 4_000_000
KEY_SPLIT_BYTES = 1 << 28   # Dscaler files bigger than this get parallel key building
UNESC = {"t": "\t", "n": "\n", "\\": "\\", "0": "\0"}


def log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


def unescape(v: str) -> str:
    if "\\" not in v:
        return v
    out, i = [], 0
    while i < len(v):
        c = v[i]
        if c == "\\" and i + 1 < len(v):
            out.append(UNESC.get(v[i + 1], v[i + 1]))
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def csv_field(raw: str) -> str:
    if raw == "NULL":
        return "\\N"
    assert raw[0] == "=", raw
    return '"' + unescape(raw[1:]).replace('"', '""') + '"'


def load_orig(orig: Path, table: str, dim: str | None = None):
    """-> (non-key column names, frags[id] = CSV of non-key values, dimrank[id] or None).

    dimrank[id] = rank of row id's <dim> value, in order of first appearance in imdbload."""
    cols = (orig / f"{table}.cols").read_text().split()[1:]
    # The originals never change, so the encoded store is cached next to them (built once,
    # reused by every scale factor; delete orig/cache/ after re-running export_originals.sh).
    cache = orig / "cache" / f"{table}.{dim or 'nodim'}"
    if (cache / "done").exists():
        return cols, FragStore.load(cache), (load_array(cache / "dimrank", "i") if dim else None)
    di = cols.index(dim) if dim else None
    frags: list[str | None] = []
    dimrank = array("i") if dim else None
    first: dict[str, int] = {}
    with (orig / f"{table}.tsv").open(encoding="utf-8", newline="\n") as f:
        for line in f:
            parts = line.rstrip("\n").split("\t")
            rid = int(parts[0])
            if rid >= len(frags):
                frags.extend([None] * (rid + 1 - len(frags)))
                if dim:
                    dimrank.extend([0] * (rid + 1 - len(dimrank)))
            vals = parts[1:]
            frags[rid] = ",".join(csv_field(p) for p in vals)
            if dim:
                dimrank[rid] = first.setdefault(vals[di], len(first))
    store = FragStore(frags)
    del frags
    tmp = cache.with_name(cache.name + f".tmp{os.getpid()}")    # parallel jobs: atomic publish
    tmp.mkdir(parents=True, exist_ok=True)
    store.save(tmp)
    if dim:
        with open(tmp / "dimrank", "wb") as f:
            dimrank.tofile(f)
    (tmp / "done").touch()
    try:
        tmp.rename(cache)
    except OSError:                       # another job published it first
        shutil.rmtree(tmp, ignore_errors=True)
    return cols, store, dimrank


def load_array(path: Path, code: str) -> array:
    arr = array(code)
    with open(path, "rb") as f:
        arr.frombytes(f.read())
    return arr


class FragStore:
    """frags[id] -> CSV text of the non-key values (or None), stored as one bytes blob.

    A list of ~60M str objects would be copied page by page in forked writers (every access
    writes a refcount); slicing one immutable blob keeps the memory shared copy-on-write."""

    def __init__(self, frags: list[str | None] | None):
        if frags is None:                 # filled by load()
            return
        self.n = len(frags)
        self.present = array("b", (f is not None for f in frags))
        enc = [(f or "").encode("utf-8") for f in frags]
        self.offs = array("q", [0]) * (self.n + 1)
        pos = 0
        for i, b in enumerate(enc):
            pos += len(b)
            self.offs[i + 1] = pos
        self.blob = b"".join(enc)

    def save(self, d: Path) -> None:
        (d / "blob").write_bytes(self.blob)
        with open(d / "offs", "wb") as f:
            self.offs.tofile(f)
        with open(d / "present", "wb") as f:
            self.present.tofile(f)

    @classmethod
    def load(cls, d: Path) -> "FragStore":
        s = cls(None)
        s.blob = (d / "blob").read_bytes()
        s.offs = load_array(d / "offs", "q")
        s.present = load_array(d / "present", "b")
        s.n = len(s.present)
        return s

    def __len__(self) -> int:
        return self.n

    def __getitem__(self, i: int) -> str | None:
        if not self.present[i]:
            return None
        return self.blob[self.offs[i]:self.offs[i + 1]].decode("utf-8")


class Writer:
    """Splits one table's CSV rows into lightning files <db>.<table>.<seq>.csv."""

    def __init__(self, out: Path, db: str, table: str, seg: int | None = None):
        self.out, self.db, self.table, self.n, self.seq, self.f = out, db, table, 0, 0, None
        self.seg = seg          # parallel writers: file names <seg><seq> stay distinct

    def write(self, line: str) -> None:
        if self.n % ROWS_PER_FILE == 0:
            if self.f:
                self.f.close()
            name = f"{self.seq:04d}" if self.seg is None else f"{self.seg:02d}{self.seq:03d}"
            self.f = open(self.out / f"{self.db}.{self.table}.{name}.csv", "w",
                          encoding="utf-8", newline="\n")
            self.seq += 1
        self.f.write(line)
        self.n += 1

    def close(self) -> int:
        if self.f:
            self.f.close()
        return self.n


def check_columns(table: str, all_cols: list[str], nonkey: list[str], keycols: list[str]) -> list[str]:
    """Column order must be id, FK columns, non-keys -- true for every JOB table."""
    order = [c for c in all_cols if c in keycols]
    assert all_cols == ["id"] + order + nonkey, (table, all_cols)
    return order


# ---------------------------------------------------------------- referenced tables

def referenced_job(job: tuple) -> dict:
    table, a, all_cols = job
    t0 = time.time()
    dim = SORT_SPEC[table][0] if a.layout == "original" else None
    nonkey, frags, dimrank = load_orig(Path(a.orig), table, dim)
    check_columns(table, all_cols, nonkey, [])
    # Dscaler writes referenced tables grouped by joint degree, not in PK order.
    path = Path(a.dscaler_out) / f"{table}.txt"
    with open(path) as src:
        n = sum(1 for _ in src)
    tok = array("i", [-1]) * n
    with open(path) as src:
        for line in src:
            pk, t = line.split("\t")
            pk = int(pk)
            if not 0 <= pk < n or tok[pk] != -1:
                raise SystemExit(f"{table}: Dscaler PKs are not a permutation of 0..{n - 1} (at {pk})")
            tok[pk] = int(t)
    if a.layout == "original":   # sort by (dimension rank, original position, pk)
        assert n < 1 << 27 and max(tok) < 1 << 26
        keys = sorted(((dimrank[t] if dim else 0) << 53) | (t << 27) | pk for pk, t in enumerate(tok))
        order = [k & ((1 << 27) - 1) for k in keys]
        del keys
    else:
        order = range(n)
    perm = array("i", bytes(4 * n))          # perm[dscaler pk] = new 0-based index
    w = Writer(Path(a.out), a.db, table)
    for new, pk in enumerate(order):
        perm[pk] = new
        frag = frags[tok[pk]] if tok[pk] < len(frags) else None
        if frag is None:
            raise SystemExit(f"{table}: token {tok[pk]} not in original")
        w.write(f"{new + 1},{frag}\n")
    w.close()
    with open(Path(a.tmp) / f"perm.{table}.bin", "wb") as f:
        perm.tofile(f)
    log(f"{table}: {n} rows ({a.layout} layout), {time.time() - t0:.0f}s")
    return {"table": table, "rows": n}


def load_perm(tmp: Path, table: str) -> array:
    p = array("i")
    with open(tmp / f"perm.{table}.bin", "rb") as f:
        p.frombytes(f.read())
    return p


# ---------------------------------------------------------------- referencing tables

def referencing_job(job: tuple) -> dict:
    table, parts, a, all_cols = job
    t0 = time.time()
    tmp = Path(a.tmp)
    dim, sort_fk = SORT_SPEC[table] if a.layout == "original" else (None, None)
    nonkey, frags, dimrank = load_orig(Path(a.orig), table, dim)
    keycols = {c for p in parts for c in PARTS[p][1] + PARTS[p][2]}
    order = check_columns(table, all_cols, nonkey, list(keycols))
    perms = {t: load_perm(tmp, t) for t in {FK_TARGET[c] for c in keycols}}
    t_load = time.time()
    # Pass 1: "<sort key>\t<FK csv>\t<token>" per row (no text, so no embedded newlines).
    # Each Dscaler part file is cut into line-aligned chunks written by forked workers;
    # a row's global index (the last sort-key component) = part offset + chunk offset + i,
    # so the keys -- and the sorted order -- do not depend on the number of workers.
    keyed_files: list[Path] = []
    tasks = []                               # (chunk file, part, global index of its first row)
    n_in = 0
    for part in parts:
        src = Path(a.dscaler_out) / f"{part}.txt"
        chunks = split_lines(src, tmp / f"chunk.{part}.", a.key_workers if src.stat().st_size > KEY_SPLIT_BYTES else 1)
        for c, cnt in chunks:
            tasks.append((c, part, n_in))
            n_in += cnt
    keyed_files = [tmp / f"keyed.{table}.{k:03d}.txt" for k in range(len(tasks))]

    def make_keys(k: int) -> None:
        chunk, part, first = tasks[k]
        fks = PARTS[part][1]
        with open(chunk) as src, open(keyed_files[k], "w") as kf:
            for i, line in enumerate(src, start=first):
                p = line.split("\t")
                if len(p) != len(fks) + 2:
                    raise SystemExit(f"{part}: bad line {line!r}")
                t = int(p[-1])
                vals = {c: perms[FK_TARGET[c]][int(p[1 + j])] + 1 for j, c in enumerate(fks)}
                fkcsv = ",".join(str(vals[c]) if c in vals else "\\N" for c in order)
                if a.layout == "original":
                    key = f"{dimrank[t] if dim else 0:05d}{vals[sort_fk]:010d}{t:010d}{i:010d}"
                else:
                    key = f"{i:010d}"
                kf.write(f"{key}\t{fkcsv}\t{t}\n")

    fork_all(table, "keys", make_keys, len(tasks))
    for c, _, _ in tasks:
        if c.name.startswith("chunk."):
            c.unlink()
    t1 = time.time()
    # Pass 2: external sort on the fixed-width key (GNU sort merges all chunk files).
    sorted_path = tmp / f"sorted.{table}.txt"
    subprocess.run(["sort", "-t", "\t", "-k1,1", "-S", a.sort_mem, f"--parallel={a.sort_threads}",
                    "-T", str(tmp), "-o", str(sorted_path), *map(str, keyed_files)],
                   check=True, env={**os.environ, "LC_ALL": "C"})
    for f in keyed_files:
        f.unlink()
    t2 = time.time()
    # Pass 3: sequential ids in sorted order + non-key values of the token row.
    workers = a.write_workers if n_in > 2 * ROWS_PER_FILE else 1
    if workers > 1:
        n = write_parallel(sorted_path, table, frags, a, workers)
    else:
        n = write_segment(sorted_path, table, frags, a, None, 0)
    sorted_path.unlink()
    assert n == n_in, (table, n, n_in)
    t3 = time.time()
    log(f"{'+'.join(parts)} -> {table}: {n} rows ({a.layout} layout), {t3 - t0:.0f}s "
        f"[load {t_load - t0:.0f}s, keys {t1 - t_load:.0f}s x{len(tasks)}, sort {t2 - t1:.0f}s, "
        f"write {t3 - t2:.0f}s x{workers}]")
    return {"table": table, "rows": n}


def write_segment(path: Path, table: str, frags: FragStore, a, seg: int | None, first_id: int) -> int:
    """Write sorted lines of <path> as CSV rows with ids first_id+1, first_id+2, ..."""
    w = Writer(Path(a.out), a.db, table, seg)
    with open(path) as src:
        for i, line in enumerate(src, start=first_id + 1):
            _, fkcsv, t = line.rstrip("\n").split("\t")
            t = int(t)
            frag = frags[t] if t < len(frags) else None
            if frag is None:
                raise SystemExit(f"{table}: token {t} not in original")
            w.write(f"{i},{fkcsv}{',' + frag if frag else ''}\n")
    return w.close()


def count_lines(path: Path) -> int:
    return int(subprocess.run(["wc", "-l", str(path)], capture_output=True, text=True, check=True).stdout.split()[0])


def split_lines(src: Path, prefix: Path, n: int) -> list[tuple[Path, int]]:
    """Cut src into <= n line-aligned chunks (in order) -> [(chunk, line count)].

    n == 1 returns src itself (nothing is copied)."""
    if n <= 1:
        return [(src, count_lines(src))]
    subprocess.run(["split", "-n", f"l/{n}", "-d", "-a", "3", str(src), str(prefix)], check=True)
    chunks = sorted(prefix.parent.glob(prefix.name + "*"))
    return [(c, count_lines(c)) for c in chunks]


def fork_all(table: str, what: str, fn, n: int) -> None:
    """Run fn(0..n-1) in n forked children (n == 1: in this process); fail if any fails.

    Children see the parent's memory copy-on-write (arrays, FragStore blob) -- nothing is
    pickled, so this also works inside a multiprocessing pool worker."""
    if n == 1:
        fn(0)
        return
    pids = []
    for k in range(n):
        pid = os.fork()
        if pid == 0:                       # child: never returns
            code = 0
            try:
                fn(k)
            except BaseException as e:     # noqa: BLE001 -- report and exit non-zero
                print(f"{table} {what} worker {k}: {e!r}", flush=True)
                code = 2
            os._exit(code)
        pids.append(pid)
    bad = [k for k, pid in enumerate(pids) if os.waitpid(pid, 0)[1] != 0]
    if bad:
        raise SystemExit(f"{table}: {what} workers failed: {bad}")


def write_parallel(sorted_path: Path, table: str, frags: FragStore, a, workers: int) -> int:
    """Pass 3 with N forked writers over line-aligned chunks of the sorted file.

    id = global line number + 1, so each chunk's first id is the line count of the chunks
    before it; output is identical to write_segment over the whole file (only the CSV file
    boundaries differ)."""
    segs = split_lines(sorted_path, sorted_path.parent / f"seg.{table}.", workers)
    firsts = [sum(c for _, c in segs[:k]) for k in range(len(segs))]

    def write(k: int) -> None:
        n = write_segment(segs[k][0], table, frags, a, k, firsts[k])
        if n != segs[k][1]:
            raise RuntimeError(f"segment {k}: wrote {n} of {segs[k][1]} rows")

    fork_all(table, "write", write, len(segs))
    for s, _ in segs:
        s.unlink()
    return sum(c for _, c in segs)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dscaler-out", required=True)
    ap.add_argument("--orig", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--db", required=True)
    ap.add_argument("--jobs", type=int, default=6)
    ap.add_argument("--layout", choices=["original", "dscaler"], default="original")
    ap.add_argument("--tmp", help="scratch dir for permutations and sort (default: OUT/../tmp)")
    ap.add_argument("--sort-mem", default="8G")
    ap.add_argument("--sort-threads", type=int, default=8)
    ap.add_argument("--write-workers", type=int, default=8,
                    help="forked CSV writers per large referencing table (pass 3); 1 = serial")
    ap.add_argument("--key-workers", type=int, default=8,
                    help="forked sort-key builders per large Dscaler file (pass 1); 1 = serial")
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise SystemExit(f"{out} is not empty")
    a.tmp = a.tmp or str(out.parent / "tmp")
    Path(a.tmp).mkdir(parents=True, exist_ok=True)
    schema = json.loads((Path(a.orig) / "columns.json").read_text())   # from export_originals.sh
    size = lambda t: sum((Path(a.dscaler_out) / f"{p}.txt").stat().st_size for p in PARTS if PARTS[p][0] == t)
    counts: dict[str, int] = {}
    with mp.Pool(a.jobs) as pool:
        ref = sorted(REFERENCED, key=size, reverse=True)
        for r in pool.map(referenced_job, [(t, a, schema[t]) for t in ref], chunksize=1):
            counts[r["table"]] = r["rows"]
        fact = sorted({PARTS[p][0] for p in PARTS} - set(REFERENCED), key=size, reverse=True)
        jobs = [(t, [p for p in PARTS if PARTS[p][0] == t], a, schema[t]) for t in fact]
        for r in pool.map(referencing_job, jobs, chunksize=1):
            counts[r["table"]] = r["rows"]
    for f in Path(a.tmp).glob("perm.*.bin"):
        f.unlink()
    (out / "rows.json").write_text(json.dumps(counts, indent=1) + "\n")
    print(json.dumps(counts, indent=1))


if __name__ == "__main__":
    main()
