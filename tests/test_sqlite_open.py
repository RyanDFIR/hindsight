import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from pyhindsight import utils
from pyhindsight.browsers.webbrowser import WebBrowser

SIDECARS = ('', '-wal', '-shm', '-journal')

# A writer that dies mid-transaction, after its changes have spilled into the main file,
# leaving a hot rollback journal behind.
INTERRUPTED_WRITER = '''import os, sqlite3, sys
con = sqlite3.connect(sys.argv[1], isolation_level=None)
con.execute("PRAGMA cache_size=1")
con.execute("BEGIN")
con.execute("UPDATE t SET x = x + 1000")
os._exit(0)
'''


def snapshot(path):
    """Size and hash of the database and each sidecar file that exists."""
    out = {}
    for suffix in SIDECARS:
        if os.path.exists(path + suffix):
            with open(path + suffix, 'rb') as f:
                out[suffix] = hashlib.sha256(f.read()).hexdigest()
    return out


class TestOpenSqliteDb(unittest.TestCase):
    """Opening a database never changes the evidence, with or without no_copy."""

    def setUp(self):
        self.base = tempfile.mkdtemp()
        self.evidence = os.path.join(self.base, 'evidence')
        os.makedirs(self.evidence)

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def browser(self, no_copy):
        return WebBrowser('profile', 'Chrome', no_copy=no_copy, temp_dir=os.path.join(self.base, 'temp'))

    def make_wal_database(self, name):
        """A WAL database whose rows are only in its -wal, as Chrome leaves DIPS while running."""
        live = os.path.join(self.base, 'live')
        os.makedirs(live, exist_ok=True)
        con = sqlite3.connect(os.path.join(live, name))
        con.execute('PRAGMA journal_mode=WAL')
        con.execute('PRAGMA wal_autocheckpoint=0')
        con.execute('CREATE TABLE t(x)')
        con.executemany('INSERT INTO t VALUES (?)', [(i,) for i in range(50)])
        con.commit()
        # Copied while the connection is open, before closing checkpoints the WAL away.
        for suffix in ('', '-wal', '-shm'):
            shutil.copyfile(os.path.join(live, name + suffix), os.path.join(self.evidence, name + suffix))
        con.close()

    def make_hot_journal_database(self, name):
        path = os.path.join(self.evidence, name)
        con = sqlite3.connect(path)
        # A page per row, so the update below dirties more pages than the cache holds.
        con.execute('CREATE TABLE t(x, pad)')
        con.executemany('INSERT INTO t VALUES (?, randomblob(3000))', [(i,) for i in range(50)])
        con.commit()
        con.close()
        writer = os.path.join(self.base, 'writer.py')
        with open(writer, 'w') as f:
            f.write(INTERRUPTED_WRITER)
        subprocess.run([sys.executable, '-I', writer, path], check=True)
        self.assertTrue(os.path.getsize(path + '-journal'), 'no hot journal was left')

    def query(self, browser, name, sql):
        conn = utils.open_sqlite_db(browser, self.evidence, name)
        self.assertTrue(conn, browser.last_open_failure)
        try:
            return conn.execute(sql).fetchone()['n']
        finally:
            conn.close()

    def test_wal_database_is_read_and_left_unchanged(self):
        self.make_wal_database('DIPS')
        path = os.path.join(self.evidence, 'DIPS')
        self.assertEqual({'', '-wal', '-shm'}, set(snapshot(path)))
        before = snapshot(path)
        for no_copy in (False, True):
            with self.subTest(no_copy=no_copy):
                # The rows are only in the -wal, so seeing them shows it was read.
                self.assertEqual(50, self.query(self.browser(no_copy), 'DIPS', 'SELECT count(*) AS n FROM t'))
                # Opening the original in place would checkpoint and delete the -wal.
                self.assertEqual(before, snapshot(path))

    def test_hot_journal_is_rolled_back_on_the_copy_only(self):
        self.make_hot_journal_database('History')
        path = os.path.join(self.evidence, 'History')
        before = snapshot(path)
        for no_copy in (False, True):
            with self.subTest(no_copy=no_copy):
                # Part of the interrupted update is in the main file; it is undone only if
                # the journal was copied with the database and rolled back.
                self.assertEqual(49, self.query(self.browser(no_copy), 'History', 'SELECT max(x) AS n FROM t'))
                self.assertEqual(before, snapshot(path))

    def test_a_leftover_sidecar_is_not_applied_to_the_next_database(self):
        # Two same-named databases (Firefox keeps a data.sqlite per origin) are copied to
        # the same place. The first one's -journal must not be taken as the second's.
        browser = self.browser(False)
        sqlite3.connect(os.path.join(self.evidence, 'data.sqlite')).close()
        stale = os.path.join(browser.copy_dir(), 'data.sqlite-journal')
        with open(stale, 'wb') as f:
            f.write(b'not a journal for this database')
        conn = utils.open_sqlite_db(browser, self.evidence, 'data.sqlite')
        self.assertTrue(conn)
        conn.close()
        self.assertFalse(os.path.exists(stale))

    def test_a_database_gone_before_the_copy_fails_to_open(self):
        # The file exists when open_sqlite_db checks for it, then is gone by the time it is
        # copied. That must be an open failure, not an empty database with no rows.
        path = os.path.join(self.evidence, 'History')
        sqlite3.connect(path).close()
        browser = self.browser(False)
        copy_dir = browser.copy_dir

        def remove_then_copy_dir():
            if os.path.exists(path):
                os.remove(path)
            return copy_dir()

        browser.copy_dir = remove_then_copy_dir
        self.assertIsNone(utils.open_sqlite_db(browser, self.evidence, 'History'))
        self.assertIn('could not be copied', browser.last_open_failure[1])


if __name__ == '__main__':
    unittest.main()
