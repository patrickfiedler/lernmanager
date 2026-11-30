"""Per-criterion scores of each feedback upload (artifact_feedback_job.criteria_json).

Why (trial MBI Kl.6 U3 / Kl.7 U3, lernforschung trials.md): the question is whether
students revise exactly where a hint points. That needs every criterion of every
upload, before and after the hint, not only the up to 3 hints the student sees:
a criterion that is met produces no hint, and "no hint" can also mean "cut off
after 3". The service already sends `criteria` with points (contract
docs/shared/requests/2026-08-19-mbi-grading-lernmanager-feedback-loop.md); it
was dropped on import. Students never see it.

One column, NULL = older job or failed grading.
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
    ('artifact_feedback_job', 'criteria_json',
     "ALTER TABLE artifact_feedback_job ADD COLUMN criteria_json TEXT"),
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
