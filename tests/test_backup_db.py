import sqlite3
from datetime import datetime

import pytest

from deploy import backup_db


def _wal_database(path):
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE t (x)")
    conn.execute("INSERT INTO t VALUES (1)")
    conn.commit()
    return conn


def test_backup_contains_writes_still_in_the_wal(tmp_path):
    database = str(tmp_path / 'db.sqlite')
    open_conn = _wal_database(database)  # stays open, like the running service
    target = backup_db.backup(database, 'abc1234')
    assert target.endswith('_abc1234')
    assert sqlite3.connect(target).execute("SELECT x FROM t").fetchall() == [(1,)]
    open_conn.close()


def test_backup_never_overwrites(tmp_path, monkeypatch):
    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 3, 12, 26, 29)

    monkeypatch.setattr(backup_db, 'datetime', FrozenClock)
    database = str(tmp_path / 'db.sqlite')
    _wal_database(database).close()
    backup_db.backup(database, 'abc1234')
    with pytest.raises(FileExistsError):
        backup_db.backup(database, 'abc1234')


def test_missing_database_leaves_no_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        backup_db.backup(str(tmp_path / 'nothing.sqlite'), 'abc1234')
    assert list(tmp_path.iterdir()) == []
