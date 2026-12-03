"""One database backup before a deploy runs its migrations (called by update.sh).

Usage: python deploy/backup_db.py <label>

Uses SQLite's backup function, not a file copy: the service is still running and
the database is in WAL mode, so the newest writes may not be in the main file yet.
"""
import os
import sqlite3
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import DATABASE


def backup(database, label):
    """Writes <database>.backup_predeploy_<time>_<label>, returns its path.

    Never overwrites: an existing file of that name raises FileExistsError.
    """
    target = f"{database}.backup_predeploy_{datetime.now():%Y%m%d_%H%M%S}_{label}"
    if not os.path.isfile(database):
        raise FileNotFoundError(f"No database at {database}")
    open(target, 'x').close()
    source = sqlite3.connect(database)
    copy = sqlite3.connect(target)
    try:
        source.backup(copy)
    except Exception:
        os.remove(target)
        raise
    finally:
        copy.close()
        source.close()
    return target


if __name__ == '__main__':
    print(f"Backup created: {backup(DATABASE, sys.argv[1])}")
