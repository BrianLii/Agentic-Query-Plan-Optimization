#!/usr/bin/env python3
"""Convert IMDb old-text files into JOB CSVs and a TiDB seed manifest."""

from __future__ import annotations

import argparse
import csv
import gzip
import json
import re
import os
import runpy
import shutil
import sqlite3
import sys
from pathlib import Path


STATIC_TABLES = {
    "kind_type": ("id", "kind"),
    "company_type": ("id", "kind"),
    "comp_cast_type": ("id", "kind"),
    "info_type": ("id", "info"),
    "link_type": ("id", "link"),
    "role_type": ("id", "role"),
}


def find_importer() -> Path:
    candidates = []
    configured = os.environ.get("IMDBPY2SQL")
    if configured:
        candidates.append(Path(configured))
    candidates.append(Path(sys.executable).parent / "imdbpy2sql.py")
    located = shutil.which("imdbpy2sql.py")
    if located:
        candidates.append(Path(located))
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise SystemExit(
        "imdbpy2sql.py not found: create a Python 3.12 venv and run "
        "`pip install -r requirements.txt`, or set IMDBPY2SQL to its path."
    )


def patch_cinemagoer_schema() -> None:
    """Add the kind used by this 2017 snapshot before the importer builds SQL."""
    from imdb.parser.sql import dbschema

    for table in dbschema.DB_SCHEMA:
        if table.name == "KindType":
            kinds = list(table.values["kind"])
            if "tv special" not in kinds:
                kinds.append("tv special")
            table.values["kind"] = tuple(kinds)
            return
    raise RuntimeError("Cinemagoer schema does not contain KindType")


def sql_literal(value: object) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, int):
        return str(value)
    text = str(value).replace("\\", "\\\\").replace("'", "''")
    return "'" + text + "'"


def write_static_seed(sqlite_path: Path, output_path: Path) -> None:
    connection = sqlite3.connect(sqlite_path)
    try:
        lines = ["USE imdbload;", "SET NAMES utf8mb4;", ""]
        for table, columns in STATIC_TABLES.items():
            quoted_columns = ", ".join(f"`{column}`" for column in columns)
            rows = connection.execute(
                f"SELECT {', '.join(columns)} FROM {table} ORDER BY id"
            )
            for row in rows:
                values = ", ".join(sql_literal(value) for value in row)
                lines.append(
                    f"INSERT INTO `{table}` ({quoted_columns}) VALUES ({values});"
                )
            lines.append("")
    finally:
        connection.close()
    output_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def rating_row(line: str) -> tuple[str, str, str, str] | None:
    fields = [field.strip() for field in line.rstrip("\r\n").split("  ") if field.strip()]
    if len(fields) < 4 or not fields[1].isdigit():
        return None
    if not re.fullmatch(r"[0-9.*]+", fields[0]):
        return None
    if not re.fullmatch(r"\d+(?:\.\d+)?", fields[2]):
        return None
    return fields[0], fields[1], fields[2], "  ".join(fields[3:]).strip()


def episode_key(raw_title: str) -> tuple[str, str, str] | None:
    match = re.match(
        r"^(.*?) \((?:\?{4}|\d{4}(?:/[^)]*)?)\) "
        r"\{.*\(#(\d+)\.(\d+)\)\}$",
        raw_title,
    )
    if match is None:
        return None
    return match.group(1), match.group(2), match.group(3)


def episode_parent_raw(raw_title: str) -> str | None:
    match = re.match(
        r"^(.*?) \((\?{4}|\d{4}(?:/[^)]*)?)\) \{.*\}$", raw_title
    )
    if match is None:
        return None
    return f"{match.group(1)} ({match.group(2)})"


def episode_display_title(raw_title: str) -> str | None:
    match = re.search(r" \{(.*)\}$", raw_title)
    if match is None:
        return None
    return re.sub(r"\s+\(#\d+\.\d+\)$", "", match.group(1))


def rating_kind_hint(raw_title: str) -> int:
    if raw_title.endswith(" (TV)"):
        return 3
    if raw_title.endswith(" (V)"):
        return 4
    return 1


def year_in_series(series_years: str, year: str) -> bool:
    if not year.isdigit() or not series_years:
        return False
    match = re.fullmatch(r"(\d{4})-(\d{4}|\?{4})", series_years)
    if match is None:
        return False
    start = int(match.group(1))
    end = int(match.group(2)) if match.group(2).isdigit() else 9999
    return start <= int(year) <= end


def rating_title_key(raw_title: str) -> tuple[str, str, str | None]:
    from imdb.utils import analyze_title

    parsed = analyze_title(raw_title)
    title = parsed.get("title", raw_title).strip().strip('"')
    year = parsed.get("year")
    episode_of = parsed.get("episode of") or {}
    if year is None:
        year = episode_of.get("year")
    index = parsed.get("imdbIndex")
    no_episode = re.sub(r"\s+\{.*\}$", "", raw_title)
    match = re.search(r"\((\?\?\?\?|\d{4}(?:/[^)]+)?)\)$", no_episode)
    if match:
        year_token = match.group(1)
        if "/" in year_token:
            year_text, index = year_token.split("/", 1)
        else:
            year_text = year_token
        if year_text != "????":
            year = int(year_text)
        elif year is None:
            year = "????"
    if "{" not in raw_title:
        raw_name_match = re.match(
            r"^(.*?)\s+\((\?{4}|\d{4}(?:/[^)]*)?)\)(?:\s+\((?:TV|V)\))?$",
            raw_title,
        )
        if raw_name_match is not None:
            title = raw_name_match.group(1).strip().strip('"')
    return title, str(year) if year is not None else "????", index


def write_movie_info_idx(data_dir: Path, csv_dir: Path, sqlite_path: Path) -> dict[str, int]:
    """Recreate legacy IMDbPY's indexed rating table for JOB."""
    wanted_direct_keys = set()
    wanted_direct_titles = set()
    wanted_parent_specs = set()
    wanted_parent_titles = set()
    wanted_episode_coords = set()
    rating_raw_titles = set()
    state = None
    with gzip.open(data_dir / "ratings.list.gz", "rt", encoding="latin1", errors="replace") as source:
        for line in source:
            if line.startswith("TOP 250 MOVIES"):
                state = "top 250 rank"
                continue
            if line.startswith("BOTTOM 10 MOVIES"):
                state = "bottom 10 rank"
                continue
            if line.startswith("MOVIE RATINGS REPORT"):
                state = "ratings"
                continue
            parsed = rating_row(line)
            if parsed is None or state is None:
                continue
            raw_title = parsed[3]
            rating_raw_titles.add(raw_title)
            wanted_direct_keys.add(rating_title_key(raw_title))
            wanted_direct_titles.add(rating_title_key(raw_title)[0])
            display_title = episode_display_title(raw_title)
            if display_title is not None:
                wanted_direct_titles.add(display_title)
            parent_raw = episode_parent_raw(raw_title)
            if parent_raw is None:
                continue
            parent_spec = rating_title_key(parent_raw)
            wanted_parent_specs.add(parent_spec)
            wanted_parent_titles.add(parent_spec[0])
            key = episode_key(raw_title)
            if key is not None:
                wanted_episode_coords.add((parent_spec, key[1], key[2]))

    direct_candidates: dict[tuple[str, str, str | None], list[tuple[int, int]]] = {}
    direct_title_candidates: dict[str, list[tuple[int, int, str, str | None]]] = {}
    series_candidates: dict[str, list[tuple[int, str, str, str | None]]] = {}
    wanted_direct_titles.update(key[0] for key in wanted_direct_keys)
    max_title_id = 0
    with (csv_dir / "title.csv").open(encoding="latin1", newline="") as stream:
        for row in csv.reader(stream):
            if len(row) < 11:
                continue
            movie_id = int(row[0])
            max_title_id = max(max_title_id, movie_id)
            title = row[1]
            index = None if row[2] == "NULL" else row[2]
            year = row[4] if row[4] != "NULL" else "????"
            direct_key = (title, year, index)
            if direct_key in wanted_direct_keys:
                direct_candidates.setdefault(direct_key, []).append((int(row[3]), movie_id))
            if title in wanted_direct_titles:
                direct_title_candidates.setdefault(title, []).append(
                    (int(row[3]), movie_id, year, index)
                )
            if int(row[3]) == 2 and title in wanted_parent_titles:
                series_candidates.setdefault(title, []).append(
                    (movie_id, year, row[10], index)
                )

    def choose_direct(raw_title: str) -> int | None:
        parsed = rating_title_key(raw_title)
        candidates = direct_candidates.get(parsed, [])
        preferred_kind = rating_kind_hint(raw_title)
        preferred = [movie_id for kind_id, movie_id in candidates if kind_id == preferred_kind]
        if len(preferred) == 1:
            return preferred[0]
        if len(candidates) == 1:
            return candidates[0][1]
        display_title = episode_display_title(raw_title)
        title_candidates = direct_title_candidates.get(display_title or parsed[0], [])
        preferred_candidates = [
            candidate
            for candidate in title_candidates
            if candidate[0] == preferred_kind
        ]
        exact_year = [candidate for candidate in preferred_candidates if candidate[2] == parsed[1]]
        if exact_year:
            return exact_year[0][1]
        if preferred_candidates:
            return preferred_candidates[0][1]
        any_exact_year = [candidate for candidate in title_candidates if candidate[2] == parsed[1]]
        if any_exact_year:
            return any_exact_year[0][1]
        if title_candidates:
            return title_candidates[0][1]
        return None

    def choose_series(parent_spec: tuple[str, str, str | None]) -> list[int]:
        candidates = series_candidates.get(parent_spec[0], [])
        exact = [
            movie_id
            for movie_id, year, _series_years, index in candidates
            if year == parent_spec[1] and (index == parent_spec[2] or index is None)
        ]
        if exact:
            return exact
        in_range = [
            movie_id
            for movie_id, _year, series_years, index in candidates
            if (index == parent_spec[2] or index is None)
            and year_in_series(series_years, parent_spec[1])
        ]
        return in_range

    requested_episode_parents = {}
    for parent_spec in wanted_parent_specs:
        parent_ids = choose_series(parent_spec)
        if parent_ids:
            requested_episode_parents[parent_spec] = parent_ids

    episode_candidates: dict[tuple[int, str, str], list[int]] = {}
    episode_title_candidates: dict[tuple[int, str], list[int]] = {}
    if requested_episode_parents:
        requested_parent_ids = {
            parent_id
            for parent_ids in requested_episode_parents.values()
            for parent_id in parent_ids
        }
        with (csv_dir / "title.csv").open(encoding="latin1", newline="") as stream:
            for row in csv.reader(stream):
                if len(row) < 10 or row[7] == "NULL":
                    continue
                parent_id = int(row[7])
                if parent_id not in requested_parent_ids:
                    continue
                movie_id = int(row[0])
                episode_title_candidates.setdefault((parent_id, row[1]), []).append(movie_id)
                if row[8] != "NULL" and row[9] != "NULL":
                    episode_candidates.setdefault((parent_id, row[8], row[9]), []).append(movie_id)

    synthetic_title_ids: dict[str, int] = {}

    def resolve_movie_id(raw_title: str) -> int | None:
        direct_id = choose_direct(raw_title)
        if direct_id is not None:
            return direct_id
        parent_raw = episode_parent_raw(raw_title)
        if parent_raw is None:
            return synthetic_title_ids.get(raw_title)
        parent_spec = rating_title_key(parent_raw)
        parent_ids = requested_episode_parents.get(parent_spec, [])
        if not parent_ids:
            return synthetic_title_ids.get(raw_title)
        key = episode_key(raw_title)
        for parent_id in parent_ids:
            if key is not None:
                candidates = episode_candidates.get((parent_id, key[1], key[2]), [])
            else:
                title = episode_display_title(raw_title) or rating_title_key(raw_title)[0]
                candidates = episode_title_candidates.get((parent_id, title), [])
            if candidates:
                return candidates[0]
        return synthetic_title_ids.get(raw_title)

    unresolved_titles = sorted(
        raw_title for raw_title in rating_raw_titles if resolve_movie_id(raw_title) is None
    )
    if unresolved_titles:
        with (csv_dir / "title.csv").open(
            "a", encoding="latin1", newline=""
        ) as stream:
            writer = csv.writer(stream, lineterminator="\n")
            for raw_title in unresolved_titles:
                max_title_id += 1
                synthetic_title_ids[raw_title] = max_title_id
                title = episode_display_title(raw_title) or rating_title_key(raw_title)[0]
                kind_id = 7 if episode_parent_raw(raw_title) else rating_kind_hint(raw_title)
                year = rating_title_key(raw_title)[1]
                if year == "????":
                    year = "NULL"
                parent_spec = rating_title_key(episode_parent_raw(raw_title)) if episode_parent_raw(raw_title) else None
                parent_ids = requested_episode_parents.get(parent_spec, []) if parent_spec else []
                key = episode_key(raw_title)
                writer.writerow(
                    [
                        max_title_id,
                        title,
                        "NULL",
                        kind_id,
                        year,
                        "NULL",
                        "NULL",
                        parent_ids[0] if parent_ids else "NULL",
                        key[1] if key else "NULL",
                        key[2] if key else "NULL",
                        "NULL",
                        "NULL",
                    ]
                )

    connection = sqlite3.connect(sqlite_path)
    try:
        info_ids = dict(
            connection.execute(
                "SELECT info, id FROM info_type WHERE info IN "
                "('votes distribution', 'votes', 'rating', 'top 250 rank', 'bottom 10 rank')"
            ).fetchall()
        )
    finally:
        connection.close()
    required = {"votes distribution", "votes", "rating", "top 250 rank", "bottom 10 rank"}
    missing = required.difference(info_ids)
    if missing:
        raise RuntimeError(f"info_type is missing JOB rating types: {sorted(missing)}")

    output = csv_dir / "movie_info_idx.csv"
    row_id = 1
    unresolved = 0
    unresolved_samples = []
    ratings = 0
    top_bottom = 0
    state = None
    rank = 0
    with gzip.open(data_dir / "ratings.list.gz", "rt", encoding="latin1", errors="replace") as source:
        with output.open("w", encoding="latin1", newline="") as target:
            writer = csv.writer(target, quoting=csv.QUOTE_MINIMAL, lineterminator="\n")
            for line in source:
                if line.startswith("TOP 250 MOVIES"):
                    state, rank = "top 250 rank", 0
                    continue
                if line.startswith("BOTTOM 10 MOVIES"):
                    state, rank = "bottom 10 rank", 0
                    continue
                if line.startswith("MOVIE RATINGS REPORT"):
                    state = "ratings"
                    continue
                parsed = rating_row(line)
                if parsed is None or state is None:
                    continue
                distribution, votes, rating, raw_title = parsed
                movie_id = resolve_movie_id(raw_title)
                if movie_id is None:
                    unresolved += 1
                    if len(unresolved_samples) < 10:
                        unresolved_samples.append(raw_title)
                    continue
                if state == "ratings":
                    for info, value in (
                        ("votes distribution", distribution),
                        ("votes", votes),
                        ("rating", rating),
                    ):
                        writer.writerow([row_id, movie_id, info_ids[info], value, "NULL"])
                        row_id += 1
                    ratings += 1
                else:
                    rank += 1
                    writer.writerow([row_id, movie_id, info_ids[state], rank, "NULL"])
                    row_id += 1
                    top_bottom += 1
    if unresolved:
        sample = "; ".join(unresolved_samples)
        raise RuntimeError(
            f"could not map {unresolved} ratings.list rows to title IDs; samples: {sample}"
        )
    return {
        "ratings": ratings,
        "top_bottom": top_bottom,
        "unresolved": unresolved,
        "synthetic_titles": len(synthetic_title_ids),
    }


def count_lines(path: Path) -> int:
    with path.open("rb") as stream:
        return sum(1 for _ in stream)


def write_manifest(csv_dir: Path, output_path: Path) -> None:
    tables = {}
    for path in sorted(csv_dir.glob("*.csv")):
        tables[path.stem] = {"rows": count_lines(path), "bytes": path.stat().st_size}
    manifest = {
        "format": "JOB/Cinemagoer old-text CSV",
        "snapshot": "IMDb old text files present in imdb/ (2017-era files)",
        "tables": tables,
    }
    output_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    root = Path(__file__).resolve().parents[2]
    parser.add_argument("--data-dir", type=Path, default=root / "imdb")
    parser.add_argument("--output-dir", type=Path, default=root / "benchmark/generated")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    data_dir = args.data_dir.resolve()
    output_dir = args.output_dir.resolve()
    csv_dir = output_dir / "csv"
    if not data_dir.is_dir():
        raise SystemExit(f"IMDb data directory does not exist: {data_dir}")
    if output_dir.exists() and any(output_dir.iterdir()):
        if not args.force:
            raise SystemExit(f"output directory is not empty: {output_dir} (use --force)")
        shutil.rmtree(output_dir)
    csv_dir.mkdir(parents=True, exist_ok=True)

    importer = find_importer()
    patch_cinemagoer_schema()
    sqlite_path = output_dir / "imdb.sqlite"
    sqlite_uri = f"sqlite:///{sqlite_path}"
    sys.argv = [
        str(importer),
        "-d",
        str(data_dir),
        "-u",
        sqlite_uri,
        "-c",
        str(csv_dir),
        "--sqlite-transactions",
        "--csv-only-write",
    ]
    runpy.run_path(str(importer), run_name="__main__")
    rating_stats = write_movie_info_idx(data_dir, csv_dir, sqlite_path)
    write_static_seed(sqlite_path, output_dir / "static-data.sql")
    write_manifest(csv_dir, output_dir / "manifest.json")
    manifest_path = output_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["movie_info_idx"] = rating_stats
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"Prepared CSVs in {csv_dir}")
    print(f"Manifest: {output_dir / 'manifest.json'}")


if __name__ == "__main__":
    main()
