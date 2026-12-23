"""quiz_attempt.offen: free-text answers of the attempt still waiting for a verdict.

The answers are saved on submit and graded afterwards (quiz_async.py).
"""
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import DATABASE

# Written out in full: tests/test_schema_parity.py greps for this literal text.
STATEMENT = "ALTER TABLE quiz_attempt ADD COLUMN offen INTEGER NOT NULL DEFAULT 0"


def run():
    conn = sqlite3.connect(DATABASE)
    try:
        if 'offen' in {row[1] for row in conn.execute("PRAGMA table_info(quiz_attempt)")}:
            print("  quiz_attempt.offen already exists, skipping.")
        else:
            conn.execute(STATEMENT)
            conn.commit()
            print("  Added quiz_attempt.offen.")
        print("Done.")
    finally:
        conn.close()


if __name__ == '__main__':
    run()
