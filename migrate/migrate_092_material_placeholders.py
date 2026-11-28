"""Template materials carry the placeholder texts students must replace.

Why (grading-with-llm 2026-09-19, MBI built the field 2026-11-06, request
2026-09-19-grading-with-llm-hint-students-about-leftover-placeholders-...): a
student who hands in "[Dein Name]" or "[Lina]" should see a hint on upload, before
the grade. The list comes with the unit JSON as `placeholders` on the template
material; Lernmanager stores it here and the artifact gate checks against it.

One column, material.placeholders_json (JSON list of strings), NULL = none.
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
    ('material', 'placeholders_json',
     "ALTER TABLE material ADD COLUMN placeholders_json TEXT"),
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
