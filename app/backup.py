from __future__ import annotations

import argparse
import os
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

BACKUP_PREFIX = "arr-orchestrator-"
BACKUP_SUFFIX = ".db"
BACKUP_NAME_PATTERN = re.compile(r"^arr-orchestrator-\d{8}T\d{12}Z\.db$")


def backup_database(
    database_path: Path, backup_dir: Path, retain: int = 7
) -> Path:
    if not database_path.is_file():
        raise ValueError("The database does not exist.")
    if isinstance(retain, bool) or retain < 1:
        raise ValueError("The backup retention count must be at least 1.")

    if backup_dir.exists():
        if not backup_dir.is_dir():
            raise ValueError("The backup directory path is not a directory.")
    else:
        backup_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.chmod(backup_dir, 0o700)

    target = _reserve_backup_path(backup_dir)
    try:
        with (
            closing(sqlite3.connect(database_path)) as source,
            closing(sqlite3.connect(target)) as destination,
        ):
            source.execute("PRAGMA busy_timeout = 5000")
            source.backup(destination)
        os.chmod(target, 0o600)
    except BaseException:
        target.unlink(missing_ok=True)
        raise

    _prune_backups(backup_dir, retain)
    return target


def _reserve_backup_path(backup_dir: Path) -> Path:
    timestamp = datetime.now(UTC)
    while True:
        filename = (
            f"{BACKUP_PREFIX}{timestamp.strftime('%Y%m%dT%H%M%S%fZ')}{BACKUP_SUFFIX}"
        )
        candidate = backup_dir / filename
        try:
            descriptor = os.open(
                candidate, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600
            )
        except FileExistsError:
            timestamp += timedelta(microseconds=1)
            continue
        os.close(descriptor)
        return candidate


def _prune_backups(backup_dir: Path, retain: int) -> None:
    backups = sorted(
        (
            path
            for path in backup_dir.iterdir()
            if not path.is_symlink()
            and path.is_file()
            and BACKUP_NAME_PATTERN.fullmatch(path.name) is not None
        ),
        key=lambda path: path.name,
    )
    for expired in backups[:-retain]:
        expired.unlink()


def main() -> None:
    parser = argparse.ArgumentParser(description="Create a SQLite database backup.")
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--backup-dir", type=Path, required=True)
    parser.add_argument("--retain", type=int, default=7)
    arguments = parser.parse_args()
    backup_path = backup_database(
        arguments.database, arguments.backup_dir, retain=arguments.retain
    )
    print(backup_path)


if __name__ == "__main__":
    main()
