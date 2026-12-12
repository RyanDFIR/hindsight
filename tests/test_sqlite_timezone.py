"""A SQLite file can be read without knowing how Hindsight was run (#422).

Timestamps were local time in the run's zone with no offset, and nothing in the file
named the zone. They now carry their offset, as JSONL's do, and a run_metadata table
records the run.
"""
import datetime
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
import zoneinfo

from pyhindsight import __version__
from pyhindsight.analysis import AnalysisSession
from pyhindsight.utils import with_precision
from tests.test_sqlite_date_nulls import _url_item

NEW_YORK = zoneinfo.ZoneInfo('America/New_York')
FIREFOX_FIXTURE = os.path.join('tests', 'fixtures', 'firefox')


def write_sqlite(items, timezone=NEW_YORK):
    session = AnalysisSession.__new__(AnalysisSession)
    session.parsed_artifacts = items
    session.parsed_storage = []
    session.parsed_extension_data = []
    session.parsed_sync_data = []
    session.preferences = []
    session.installed_extensions = None
    session.timezone = timezone
    fd, path = tempfile.mkstemp(suffix='.sqlite')
    os.close(fd)
    os.remove(path)
    session.generate_sqlite(path)
    con = sqlite3.connect(path)
    try:
        return [r[0] for r in con.execute('SELECT timestamp FROM timeline ORDER BY rowid')]
    finally:
        con.close()
        os.remove(path)


class TestTimestampsCarryTheirOffset(unittest.TestCase):

    def test_the_offset_follows_daylight_saving(self):
        winter = datetime.datetime(2024, 1, 15, 12, tzinfo=datetime.UTC).astimezone(NEW_YORK)
        summer = datetime.datetime(2024, 7, 15, 12, tzinfo=datetime.UTC).astimezone(NEW_YORK)
        self.assertEqual(['2024-01-15T07:00:00-05:00', '2024-07-15T08:00:00-04:00'],
                         write_sqlite([_url_item(winter), _url_item(summer)]))

    def test_sqlite_reads_the_offset_as_the_same_instant(self):
        winter = datetime.datetime(2024, 1, 15, 12, tzinfo=datetime.UTC).astimezone(NEW_YORK)
        [value] = write_sqlite([_url_item(winter)])
        con = sqlite3.connect(':memory:')
        self.addCleanup(con.close)
        self.assertEqual('2024-01-15 12:00:00', con.execute('SELECT datetime(?)', (value,)).fetchone()[0])

    def test_the_sources_precision_is_kept(self):
        ms = with_precision(datetime.datetime(2024, 1, 15, 12, 0, 0, 120000, tzinfo=datetime.UTC), 'ms')
        us = with_precision(datetime.datetime(2024, 1, 15, 12, 0, 0, 123456, tzinfo=datetime.UTC), 'us')
        self.assertEqual(['2024-01-15T12:00:00.120+00:00', '2024-01-15T12:00:00.123456+00:00'],
                         write_sqlite([_url_item(ms), _url_item(us)], timezone=datetime.UTC))

    def test_an_absent_time_is_still_null(self):
        self.assertEqual([None], write_sqlite([_url_item(None)]))


class TestTheThreeFormatsAgree(unittest.TestCase):
    """SQLite now writes a time as the same string JSONL does."""

    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.mkdtemp()
        cls.session = AnalysisSession(input_path=FIREFOX_FIXTURE, no_copy=True,
                                      temp_dir=cls.temp, timezone=NEW_YORK)
        assert cls.session.run()
        cls.session.generate_sqlite(os.path.join(cls.temp, 'o.sqlite'))
        cls.session.generate_jsonl(os.path.join(cls.temp, 'o.jsonl'))
        con = sqlite3.connect(os.path.join(cls.temp, 'o.sqlite'))
        cls.sql_times = [r[0] for r in con.execute(
            'SELECT timestamp FROM timeline WHERE timestamp IS NOT NULL')]
        cls.run_row = con.execute('SELECT * FROM run_metadata').fetchall()
        con.close()
        with open(os.path.join(cls.temp, 'o.jsonl'), encoding='utf-8') as f:
            cls.jsonl_times = {json.loads(line)['datetime'] for line in f if line.strip()}

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.temp, ignore_errors=True)

    def test_every_sqlite_time_has_an_offset(self):
        self.assertTrue(self.sql_times)
        for value in self.sql_times:
            with self.subTest(value=value):
                self.assertIsNotNone(datetime.datetime.fromisoformat(value).utcoffset())

    def test_every_sqlite_time_is_a_jsonl_time(self):
        self.assertEqual(set(), set(self.sql_times) - self.jsonl_times)

    def test_the_run_is_recorded(self):
        [(version, run_started, timezone, input_path)] = self.run_row
        self.assertEqual(__version__, version)
        self.assertEqual('America/New_York', timezone)
        self.assertEqual(os.path.abspath(FIREFOX_FIXTURE), input_path)
        started = datetime.datetime.fromisoformat(run_started)
        self.assertEqual(datetime.timedelta(0), started.utcoffset())
        self.assertLess(datetime.datetime.now(datetime.UTC) - started, datetime.timedelta(minutes=10))


class TestRunMetadataInputPath(unittest.TestCase):

    def test_a_relative_path_is_the_one_the_run_read(self):
        # Resolved when the run starts: resolved at export, it would follow the working
        # directory to wherever it had moved by then.
        temp = tempfile.mkdtemp()
        cwd = os.getcwd()
        try:
            session = AnalysisSession(input_path=FIREFOX_FIXTURE, no_copy=True,
                                      temp_dir=os.path.join(temp, 't'), timezone=NEW_YORK)
            assert session.run()
            elsewhere = os.path.join(temp, 'elsewhere')
            os.makedirs(elsewhere)
            os.chdir(elsewhere)
            session.generate_sqlite(os.path.join(temp, 'o.sqlite'))
        finally:
            os.chdir(cwd)
        con = sqlite3.connect(os.path.join(temp, 'o.sqlite'))
        try:
            [(recorded,)] = con.execute('SELECT input_path FROM run_metadata').fetchall()
        finally:
            con.close()
            shutil.rmtree(temp, ignore_errors=True)
        self.assertEqual(os.path.join(cwd, FIREFOX_FIXTURE), recorded)

    def test_a_session_that_never_ran_resolves_its_path_at_export(self):
        session = AnalysisSession.__new__(AnalysisSession)
        session.input_path = FIREFOX_FIXTURE
        session.parsed_artifacts = []
        session.parsed_storage = []
        session.parsed_extension_data = []
        session.parsed_sync_data = []
        session.preferences = []
        session.installed_extensions = None
        fd, path = tempfile.mkstemp(suffix='.sqlite')
        os.close(fd)
        os.remove(path)
        try:
            session.generate_sqlite(path)
            con = sqlite3.connect(path)
            self.assertEqual([(os.path.abspath(FIREFOX_FIXTURE),)],
                             con.execute('SELECT input_path FROM run_metadata').fetchall())
            con.close()
        finally:
            os.remove(path)


class TestRunMetadataWithoutARun(unittest.TestCase):

    def test_a_session_that_never_ran_still_writes_the_table(self):
        session = AnalysisSession.__new__(AnalysisSession)
        session.parsed_artifacts = []
        session.parsed_storage = []
        session.parsed_extension_data = []
        session.parsed_sync_data = []
        session.preferences = []
        session.installed_extensions = None
        fd, path = tempfile.mkstemp(suffix='.sqlite')
        os.close(fd)
        os.remove(path)
        try:
            session.generate_sqlite(path)
            con = sqlite3.connect(path)
            self.assertEqual([(__version__, None, None, None)],
                             con.execute('SELECT * FROM run_metadata').fetchall())
            con.close()
        finally:
            os.remove(path)


if __name__ == '__main__':
    unittest.main()
