"""student_task.bremse_geloest: the topic was once genuinely finished, so the final
artifact check no longer holds it (MBI request 2026-12-03, spec § 6). Set for every
topic closed before the brake existed: none of them reopens.
"""
import os
import shutil
import sqlite3
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import DATABASE

# Written out in full: tests/test_schema_parity.py greps for this literal text.
NEW_COLUMNS = [
    ('student_task', 'bremse_geloest',
     "ALTER TABLE student_task ADD COLUMN bremse_geloest INTEGER NOT NULL DEFAULT 0"),
]


def add(conn):
    """Adds the column and releases closed topics, once. Returns rows released."""
    released = 0
    for table, column, statement in NEW_COLUMNS:
        if column in {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}:
            print(f"  {table}.{column} already exists, skipping.")
            continue
        conn.execute(statement)
        released = conn.execute(
            "UPDATE student_task SET bremse_geloest = 1 WHERE abgeschlossen = 1").rowcount
    return released


def run():
    backup_path = f"{DATABASE}.backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    shutil.copy2(DATABASE, backup_path)
    print(f"Backup created: {backup_path}")

    conn = sqlite3.connect(DATABASE)
    try:
        print(f"Done. {add(conn)} closed topic(s) released.")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == '__main__':
    run()
