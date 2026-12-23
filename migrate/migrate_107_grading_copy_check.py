"""Copy check from the grading service: links between students' files, template notes.

grading_copy_link is not per run on purpose: a later upload can link to a student of
an earlier run. Suspicions about minors: teachers only, dropped by anonymize_db.py.
"""
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import DATABASE

# Written out in full: tests/test_schema_parity.py greps for this literal text.
NEW_COLUMNS = [
    ('grading_result', 'template_status', "ALTER TABLE grading_result ADD COLUMN template_status TEXT"),
    ('grading_run', 'copy_status', "ALTER TABLE grading_run ADD COLUMN copy_status TEXT"),
]

NEW_TABLES = """
CREATE TABLE IF NOT EXISTS grading_copy_link (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    login TEXT NOT NULL,
    other_job_id TEXT NOT NULL,
    other_login TEXT NOT NULL,
    data_json TEXT NOT NULL,
    UNIQUE (job_id, login, other_job_id, other_login)
);
CREATE INDEX IF NOT EXISTS idx_grading_copy_link_other ON grading_copy_link(other_job_id, other_login);
"""


def run():
    conn = sqlite3.connect(DATABASE)
    try:
        for table, column, statement in NEW_COLUMNS:
            if column in {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}:
                print(f"  {table}.{column} already exists, skipping.")
                continue
            conn.execute(statement)
            print(f"  Added {table}.{column}.")
        conn.executescript(NEW_TABLES)
        conn.commit()
        print("Done.")
    finally:
        conn.close()


if __name__ == '__main__':
    run()
