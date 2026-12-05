"""Export a private, consistent SQLite migration copy (no Bark configuration or outbox)."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from src.watch.store import Store

TABLES = {
    "watch_targets": "id",
    "post_versions": "target_id, version",
    "check_runs": "id",
}


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def identifiers(values: list[str]) -> str:
    return ", ".join('"' + value.replace('"', '""') + '"' for value in values)


def integrity(db: sqlite3.Connection) -> None:
    if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise ValueError("SQLite quick_check failed.")
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("SQLite foreign_key_check failed.")


def export_history(source: Path, destination: Path) -> dict:
    source = source.resolve(strict=True)
    destination = destination.resolve()
    if source == destination or destination.exists():
        raise ValueError("Destination must be a new file; no in-place overwrite.")
    if not destination.parent.is_dir():
        raise ValueError("Create a private destination directory first.")
    if any((folder / ".git").exists() for folder in destination.parents):
        raise ValueError("Refusing to export a history file inside a Git worktree.")

    with TemporaryDirectory(prefix=".watch-export-", dir=destination.parent) as directory:
        scratch = Path(directory)
        snapshot, clean = scratch / "source.sqlite3", scratch / "clean.sqlite3"
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=10)) as live:
            with closing(sqlite3.connect(snapshot)) as copied:
                live.backup(copied)
        Store(clean)
        counts = {}
        with closing(sqlite3.connect(clean, uri=True)) as out:
            out.execute("PRAGMA foreign_keys=ON")
            out.execute("PRAGMA journal_mode=DELETE")
            out.execute("ATTACH DATABASE ? AS old", (snapshot.as_uri() + "?mode=ro",))
            with out:
                for table in TABLES:
                    have = [row[1] for row in out.execute(f"PRAGMA old.table_info({table})")]
                    want = [row[1] for row in out.execute(f"PRAGMA main.table_info({table})")]
                    if set(have) != set(want):
                        raise ValueError(f"Incompatible schema for {table}; do not overwrite the original.")
                    columns = identifiers(want)
                    out.execute(f"INSERT INTO main.{table} ({columns}) SELECT {columns} FROM old.{table}")
                    if any(out.execute(
                        f"SELECT {columns} FROM {a}.{table} EXCEPT SELECT {columns} FROM {b}.{table}"
                    ).fetchone() is not None for a, b in (("main", "old"), ("old", "main"))):
                        raise ValueError(f"Snapshot content differs in {table}.")
                    counts[table] = out.execute(f"SELECT count(*) FROM main.{table}").fetchone()[0]
            out.execute("DETACH DATABASE old")
            integrity(out)
        os.chmod(clean, 0o600)
        digest = sha256(clean)
        os.link(clean, destination)  # Publish the finished file, atomically and without replacing anything.
    return {
        "sqlite_quick_check": "ok",
        "foreign_key_check": "ok",
        "counts": counts,
        "bark_configuration_or_outbox_copied": False,
        "bytes": destination.stat().st_size,
        "sha256": digest,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(export_history(args.source, args.output), ensure_ascii=False))
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"History export failed: {error}\n")


if __name__ == "__main__":
    main()
