"""Per-class opt-in: free-text questions in the login warm-up.

Why (Chemie 2026-11-18, request 2026-11-18-lernmanager-freitext-fragen-im-warm-up-...):
the warm-up is meant as delayed retrieval without help, and without free text
the Chemie pool is too thin. Each free-text answer is an LLM call (a few seconds,
counts against the hourly limit), so it is off by default and set per class by
the teacher. At most one free-text question of three per warm-up, same Leitner
intervals as every other type.

One column, klasse.warmup_freitext, default 0.
"""
import shutil
import sqlite3
import sys
import os
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import DATABASE

# Written out in full: tests/test_schema_parity.py greps for this literal text.
NEW_COLUMNS = [
    ('klasse', 'warmup_freitext',
     "ALTER TABLE klasse ADD COLUMN warmup_freitext INTEGER NOT NULL DEFAULT 0"),
]


def run():
    backup_path = f"{DATABASE}.backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    shutil.copy2(DATABASE, backup_path)
    print(f"Backup created: {backup_path}")

    conn = sqlite3.connect(DATABASE)
    try:
        added = 0
        for table, column, statement in NEW_COLUMNS:
            cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if column in cols:
                print(f"  {table}.{column} already exists, skipping.")
                continue
            conn.execute(statement)
            print(f"  Added {table}.{column}.")
            added += 1
        conn.commit()
        print(f"\nDone. {added} column(s) added.")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == '__main__':
    run()
