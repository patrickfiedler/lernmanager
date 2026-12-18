"""Help level: task.hilfe_standard, student.hilfe_stufe, table hilfe_anzeige.

task.hilfe_standard: the topic's default level 0-2 (MBI sets it per unit).
student.hilfe_stufe: the student's own choice 0-2, NULL = automatic (the topic's value).
hilfe_anzeige: which level a student was shown in an Aufgabe, one row per change.
"""
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import DATABASE

# Written out in full: tests/test_schema_parity.py greps for this literal text.
NEW_COLUMNS = [
    ('task', 'hilfe_standard',
     "ALTER TABLE task ADD COLUMN hilfe_standard INTEGER NOT NULL DEFAULT 0"),
    ('student', 'hilfe_stufe',
     "ALTER TABLE student ADD COLUMN hilfe_stufe INTEGER"),
]

NEW_TABLES = """
CREATE TABLE IF NOT EXISTS hilfe_anzeige (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id INTEGER NOT NULL,
    subtask_id INTEGER NOT NULL,
    eingestellt INTEGER,
    standard INTEGER NOT NULL,
    wirksam INTEGER NOT NULL,
    hoechste INTEGER NOT NULL,
    zeit TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    FOREIGN KEY (student_id) REFERENCES student(id) ON DELETE CASCADE,
    FOREIGN KEY (subtask_id) REFERENCES subtask(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_hilfe_anzeige_student_subtask
    ON hilfe_anzeige(student_id, subtask_id, id);
"""


def run():
    conn = sqlite3.connect(DATABASE)
    try:
        for table, column, statement in NEW_COLUMNS:
            cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            if column in cols:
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
