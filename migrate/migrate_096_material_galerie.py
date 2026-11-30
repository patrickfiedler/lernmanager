"""Picture galleries as a material type (material.bilder_json).

Why (MBI request docs/shared/requests/2026-09-18-mbi-bildergalerie-...):
step-by-step screenshots, one picture per step with a short caption, shown in
the split pane with Weiter/Zurück. A gallery is one material row with
typ 'galerie'; bilder_json holds [{"pfad", "text"}] in display order, pfad
stored like a 'datei' pfad ('<topic folder>/<file>'). material.pfad holds the
first picture so the NOT NULL column and existing code keep working.

NULL = not a gallery.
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
    ('material', 'bilder_json',
     "ALTER TABLE material ADD COLUMN bilder_json TEXT"),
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
