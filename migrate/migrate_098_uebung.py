"""subtask.uebung_json + table uebung_antwort: practice question between steps.

uebung_antwort is append-only: one row per saved version, so the answer from
before the model answer was shown stays next to the improved ones.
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
    ('subtask', 'uebung_json',
     "ALTER TABLE subtask ADD COLUMN uebung_json TEXT"),
]

NEW_TABLES = """
CREATE TABLE IF NOT EXISTS uebung_antwort (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id INTEGER NOT NULL,
    subtask_id INTEGER NOT NULL,
    frage TEXT NOT NULL,
    antwort TEXT NOT NULL,
    zeit TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    FOREIGN KEY (student_id) REFERENCES student(id) ON DELETE CASCADE,
    FOREIGN KEY (subtask_id) REFERENCES subtask(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_uebung_antwort_student_subtask
    ON uebung_antwort(student_id, subtask_id);
"""


def run():
    backup_path = f"{DATABASE}.backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    shutil.copy2(DATABASE, backup_path)
    print(f"Backup created: {backup_path}")

    conn = sqlite3.connect(DATABASE)
    try:
        for table, column, statement in NEW_COLUMNS:
            cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if column in cols:
                print(f"  {table}.{column} already exists, skipping.")
                continue
            conn.execute(statement)
            print(f"  Added {table}.{column}.")
        conn.executescript(NEW_TABLES)
        conn.commit()
        print("\nDone.")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == '__main__':
    run()
