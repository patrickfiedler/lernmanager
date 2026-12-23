"""quiz_verdict: settled right/wrong for a free-text answer, looked up before any model call.

Key = question + expected answer (hash) + normalised student answer, so an edited
question stops matching by itself. source: teacher | auto (imported); teacher wins.
"""
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import DATABASE

NEW_TABLES = """
CREATE TABLE IF NOT EXISTS quiz_verdict (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    frage_hash TEXT NOT NULL,
    antwort_norm TEXT NOT NULL,
    richtig INTEGER NOT NULL,
    source TEXT NOT NULL,
    frage TEXT NOT NULL,
    erwartet TEXT NOT NULL,
    zeit TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    UNIQUE (frage_hash, antwort_norm)
);
"""


def run():
    conn = sqlite3.connect(DATABASE)
    try:
        conn.executescript(NEW_TABLES)
        conn.commit()
        print("Done.")
    finally:
        conn.close()


if __name__ == '__main__':
    run()
