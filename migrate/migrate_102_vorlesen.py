"""student.vorlesen: teacher switch for read-aloud, per student, off by default."""
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import DATABASE

# Written out in full: tests/test_schema_parity.py greps for this literal text.
STATEMENT = "ALTER TABLE student ADD COLUMN vorlesen INTEGER NOT NULL DEFAULT 0"


def run():
    conn = sqlite3.connect(DATABASE)
    try:
        if 'vorlesen' in {row[1] for row in conn.execute("PRAGMA table_info(student)")}:
            print("  student.vorlesen already exists, skipping.")
            return
        conn.execute(STATEMENT)
        conn.commit()
        print("Done.")
    finally:
        conn.close()


if __name__ == '__main__':
    run()
