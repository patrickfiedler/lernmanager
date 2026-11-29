"""AI feedback per upload from the grading service on the m920x.

Why (MBI pilot Kl.6 Unit 3 + Kl.7 Unit 3, contract in
docs/shared/requests/2026-08-19-mbi-grading-lernmanager-feedback-loop.md): after a
passed gate the upload goes to the grading service in feedback mode, the hints
come back by callback and show on the topic page.

- klasse.ki_rueckmeldung, default 0: AI processing of student work is not
  approved in general, so the teacher switches it on per class.
- artifact_feedback_job: one row per upload sent. The zip is kept until the
  service accepts it, so a retry sends the same bytes (the service recognises a
  repeat by idempotency_key + archive hash).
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
    ('klasse', 'ki_rueckmeldung',
     "ALTER TABLE klasse ADD COLUMN ki_rueckmeldung INTEGER NOT NULL DEFAULT 0"),
]

NEW_TABLE = """
CREATE TABLE IF NOT EXISTS artifact_feedback_job (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id INTEGER NOT NULL,
    student_task_id INTEGER NOT NULL,
    subtask_id INTEGER NOT NULL,
    task_pos INTEGER NOT NULL,
    rubric TEXT NOT NULL,
    login TEXT NOT NULL,
    lernpfad TEXT,
    filename TEXT NOT NULL,
    archive BLOB,
    status TEXT NOT NULL DEFAULT 'pending',
    job_id TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    error TEXT,
    hints_json TEXT,
    model TEXT,
    created_at TEXT NOT NULL,
    sent_at TEXT,
    done_at TEXT
)
"""

INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_feedback_job_status ON artifact_feedback_job(status)",
    "CREATE INDEX IF NOT EXISTS idx_feedback_job_topic ON artifact_feedback_job(student_task_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_feedback_job_job_id ON artifact_feedback_job(job_id) "
    "WHERE job_id IS NOT NULL",
]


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
        conn.execute(NEW_TABLE)
        for statement in INDEXES:
            conn.execute(statement)
        print("  artifact_feedback_job ready.")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == '__main__':
    run()
