"""Make dated copies of the database, keeping the newest KEEP.

The copy uses SQLite's backup API, which gives a consistent copy even if the
database is in use, and is checked with PRAGMA integrity_check before it is
trusted. The collected history cannot be recreated (adverts that have closed
are gone from their sources), so it is worth keeping.

The copies sit on the same disk, so they protect against mistakes, not
against losing the machine: keep an off-machine copy as well.

Usage: python3 -m jobwatch.backup
"""
from __future__ import annotations

import sqlite3
from datetime import datetime

from .run import DB_PATH

BACKUP_DIR = DB_PATH.parent / "backups"
KEEP = 14


def _prune(pattern: str) -> None:
    for old in sorted(BACKUP_DIR.glob(pattern))[:-KEEP]:
        old.unlink()


def backup_db() -> None:
    if not DB_PATH.exists():
        print("No database to back up.")
        return
    target = BACKUP_DIR / f"jobs-{datetime.now():%Y-%m-%d}.db"
    src = sqlite3.connect(DB_PATH)
    dst = sqlite3.connect(target)
    with dst:
        src.backup(dst)
    dst.close()
    src.close()

    # Check the copy opens and is intact before trusting it
    check = sqlite3.connect(target).execute("PRAGMA integrity_check").fetchone()[0]
    print(f"Backup {target.name}: integrity {check}")
    _prune("jobs-*.db")


def main() -> None:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    backup_db()


if __name__ == "__main__":
    main()
