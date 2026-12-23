"""Private review note and deviation reason per grading result (hidden from students).

grading_result.review_note: free text, the teacher's remark on the model's grading.
grading_result.deviation_reason: model_error | outside_knowledge | other, NULL = none.
Request: shared-decisions/requests/2026-12-23-grading-with-llm-teacher-review-private-note-...
"""
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import DATABASE

# Written out in full: tests/test_schema_parity.py greps for this literal text.
NEW_COLUMNS = [
    ('review_note', "ALTER TABLE grading_result ADD COLUMN review_note TEXT"),
    ('deviation_reason', "ALTER TABLE grading_result ADD COLUMN deviation_reason TEXT"),
]


def run():
    conn = sqlite3.connect(DATABASE)
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(grading_result)")}
        for column, statement in NEW_COLUMNS:
            if column in cols:
                print(f"  grading_result.{column} already exists, skipping.")
                continue
            conn.execute(statement)
            print(f"  Added grading_result.{column}.")
        conn.commit()
        print("Done.")
    finally:
        conn.close()


if __name__ == '__main__':
    run()
