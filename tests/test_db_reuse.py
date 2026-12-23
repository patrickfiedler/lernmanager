"""db_session reuses one connection per thread (models._borrow / _give_back).

Each test is something close() used to guarantee and reuse must keep.
"""
import sqlite3
import threading

import pytest
from flask import g

import config
import models


@pytest.fixture
def table(db):
    with models.db_session() as conn:
        conn.execute('CREATE TABLE t (x INTEGER)')
        conn.executemany('INSERT INTO t VALUES (?)', [(1,), (2,)])


def _count():
    with models.db_session() as conn:
        return conn.execute('SELECT COUNT(*) FROM t').fetchone()[0]


def _used():
    with models.db_session() as conn:
        return conn


def test_next_session_gets_the_same_connection(table):
    assert _used() is _used()


def test_nested_session_has_its_own_connection_and_commit(table):
    with pytest.raises(RuntimeError):
        with models.db_session() as outer:
            with models.db_session() as inner:
                assert inner is not outer
                inner.execute('INSERT INTO t VALUES (3)')
            outer.execute('INSERT INTO t VALUES (4)')
            raise RuntimeError
    with models.db_session() as conn:
        assert [r[0] for r in conn.execute('SELECT x FROM t ORDER BY x')] == [1, 2, 3]


def test_half_read_query_does_not_pin_old_data(table):
    with models.db_session() as conn:
        cursor = conn.execute('SELECT x FROM t')
        cursor.fetchone()
    other = sqlite3.connect(config.DATABASE)
    with other:
        other.execute('INSERT INTO t VALUES (3)')
    other.close()
    assert _count() == 3
    with pytest.raises(sqlite3.ProgrammingError):
        cursor.fetchone()  # closed with its session, as before


def test_interrupted_session_leaves_nothing_behind(table):
    # Not an Exception, so db_session neither commits nor rolls back
    with pytest.raises(KeyboardInterrupt):
        with models.db_session() as conn:
            conn.execute('INSERT INTO t VALUES (3)')
            raise KeyboardInterrupt
    assert _count() == 2


def test_read_only_request_still_writes_nothing(app, table):
    with app.test_request_context():
        g.read_only = True
        with models.db_session() as conn:
            conn.execute('INSERT INTO t VALUES (3)')
    assert _count() == 2


def test_other_database_file_gets_a_new_connection(table, tmp_path):
    first = _used()
    config.DATABASE = str(tmp_path / 'other.db')
    assert _used() is not first


def test_each_thread_has_its_own_connection(table):
    mine, theirs = _used(), []
    thread = threading.Thread(target=lambda: theirs.append(_used()))
    thread.start()
    thread.join()
    assert theirs and theirs[0] is not mine
