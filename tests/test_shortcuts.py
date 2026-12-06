import contextlib
import datetime
import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

import openpyxl

from pyhindsight.analysis import AnalysisSession, HindsightEncoder
from pyhindsight.browsers.chrome import Chrome

UTC = datetime.timezone.utc

# The current table, as ShortcutsDatabase::DoMigration(-1) creates it
# (components/omnibox/browser/shortcuts_database.cc).
SCHEMA_V2 = '''CREATE TABLE omni_box_shortcuts(id VARCHAR PRIMARY KEY, text VARCHAR, fill_into_edit VARCHAR,
    url VARCHAR, document_type INTEGER, contents VARCHAR, contents_class VARCHAR, description VARCHAR,
    description_class VARCHAR, transition INTEGER, type INTEGER, keyword VARCHAR,
    last_access_time INTEGER, number_of_hits INTEGER)'''

# v1 and earlier: no document_type column.
SCHEMA_V1 = SCHEMA_V2.replace('document_type INTEGER,', '')

META = '''CREATE TABLE meta(key LONGVARCHAR NOT NULL UNIQUE PRIMARY KEY, value LONGVARCHAR);
          INSERT INTO meta VALUES ('version', '2');'''

# From bf4sa_2025_bob-1/Default/Shortcuts: "mail" completed to the Gmail URL, and a search
# suggestion taken for "new octopus".
MAIL = ('a1', 'mail', 'https://mail.google.com', 'https://mail.google.com/', 0, 'mail.google.com', '0,1',
        'Aquatic Nature Discovery Mail', '0,0', 1, 1, '', 13395262291071047, 3)
OCTOPUS = ('a2', 'new octopus', 'new octopus discovered',
           'https://www.google.com/search?q=new+octopus+discovered', 0, 'new octopus discovered', '0,0',
           '', '0,0', 5, 7, 'google.com', 13394308792573518, 1)

# What the single value column (XLSX Data / Value, SQLite value) shows for each.
MAIL_VALUE = ('match_type=history-url, hits=3; text "mail" -> fill_into_edit "https://mail.google.com"; '
              'description "Aquatic Nature Discovery Mail"')
# The empty description is left out; the search keyword is shown. contents never is.
OCTOPUS_VALUE = ('match_type=search-history, hits=1, keyword=google.com; '
                 'text "new octopus" -> fill_into_edit "new octopus discovered"')


def _v1_row(row):
    return row[:4] + row[5:]


class TestShortcuts(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.chrome = Chrome(self.tmp, version=[130], no_copy=True)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def _make(self, schema, rows, meta=True):
        con = sqlite3.connect(os.path.join(self.tmp, 'Shortcuts'))
        con.execute(schema)
        if meta:
            con.executescript(META)
        placeholders = ', '.join(['?'] * len(rows[0]))
        con.executemany(f'INSERT INTO omni_box_shortcuts VALUES ({placeholders})', rows)
        con.commit()
        con.close()

    def _parse(self):
        count = self.chrome.get_shortcuts(self.tmp, 'Shortcuts', [130])
        return count, {r.name: r for r in self.chrome.parsed_artifacts}

    def test_rows(self):
        self._make(SCHEMA_V2, [MAIL, OCTOPUS])
        count, rows = self._parse()
        self.assertEqual(count, (2, 0, 0))

        mail = rows['mail']
        self.assertEqual(mail.row_type, 'omnibox (shortcut)')
        self.assertEqual(mail.url, 'https://mail.google.com/')
        self.assertEqual(mail.value, MAIL_VALUE)
        self.assertEqual(mail.match_type, 'history-url')
        self.assertEqual(mail.number_of_hits, 3)
        self.assertTrue(mail.transition.startswith('typed'))
        self.assertEqual(mail.source_item, 'Shortcuts')
        # 13395262291071047 is WebKit microseconds (the header comment says seconds).
        self.assertEqual(mail.timestamp, datetime.datetime(2025, 6, 24, 18, 11, 31, 71047, tzinfo=UTC))
        self.assertEqual(mail.description, 'Aquatic Nature Discovery Mail')
        # Core parsers leave interpretation to plugins.
        self.assertIsNone(mail.interpretation)

        octopus = rows['new octopus']
        self.assertEqual(octopus.value, OCTOPUS_VALUE)
        # Chrome stores every default-engine search as SEARCH_HISTORY; match_type keeps that name.
        self.assertEqual(octopus.match_type, 'search-history')
        self.assertIsNone(octopus.interpretation)
        self.assertEqual(octopus.keyword, 'google.com')
        self.assertTrue(octopus.transition.startswith('generated'))

    def test_v1_schema_without_document_type(self):
        self._make(SCHEMA_V1, [_v1_row(MAIL)])
        count, rows = self._parse()
        self.assertEqual(count, (1, 0, 0))
        self.assertIsNone(rows['mail'].document_type)
        self.assertEqual(rows['mail'].match_type, 'history-url')

    def test_pre_v1_types_use_the_old_numbering(self):
        # With no meta table Chrome never ran the v1 migration, so 12 still means a bookmark title.
        bookmark = _v1_row(MAIL)[:9] + (12,) + _v1_row(MAIL)[10:]
        self._make(SCHEMA_V1, [bookmark], meta=False)
        _, rows = self._parse()
        self.assertEqual(rows['mail'].match_type, 'bookmark-title')

        # With a meta table, 12 is the current SEARCH_SUGGEST_PROFILE.
        self.assertEqual(Chrome.shortcut_match_type(12), 'search-suggest-profile')
        self.assertEqual(Chrome.shortcut_match_type(16), 'bookmark-title')
        self.assertEqual(Chrome.shortcut_match_type(99), 'unknown match type 99')

    def test_document_type(self):
        drive = MAIL[:4] + (1,) + MAIL[5:]
        self._make(SCHEMA_V2, [drive])
        _, rows = self._parse()
        self.assertEqual(rows['mail'].document_type, 'Drive doc')

    def test_missing_table_is_a_failed_artifact(self):
        sqlite3.connect(os.path.join(self.tmp, 'Shortcuts')).close()
        self.assertIsNone(self.chrome.get_shortcuts(self.tmp, 'Shortcuts', [130]))

    def test_a_malformed_type_keeps_the_row(self):
        # SQLite keeps 1.5 as REAL and 'x' as TEXT in an INTEGER column. The typed text,
        # URL and time are still good, so the row is kept and the raw value shown.
        bad_type = ('b1', 'type') + OCTOPUS[2:10] + (1.5,) + OCTOPUS[11:]
        text_type = ('b3', 'text type') + OCTOPUS[2:10] + ('x',) + OCTOPUS[11:]
        bad_doc = ('b2', 'doc') + OCTOPUS[2:4] + (1.5,) + OCTOPUS[5:]
        self._make(SCHEMA_V2, [MAIL, bad_type, text_type, bad_doc, OCTOPUS])
        count, rows = self._parse()
        self.assertEqual(count, (5, 0, 0))
        self.assertEqual(rows['type'].match_type, 'unknown match type 1.5')
        self.assertEqual(rows['text type'].match_type, "unknown match type 'x'")
        self.assertEqual(rows['doc'].document_type, 'unknown document type 1.5')
        self.assertTrue(rows['type'].value.startswith('match_type=unknown match type 1.5, hits=1'))

    def test_rows_that_still_fail_are_each_counted(self):
        # Rows with a NULL id are told apart by position when a row can't be read.
        bad = (None, 'type') + OCTOPUS[2:10] + (99,) + OCTOPUS[11:]
        self._make(SCHEMA_V2, [bad, bad, MAIL])
        original = Chrome.shortcut_match_type

        def failing(value, pre_v1=False):
            if value == 99:
                raise ValueError('unreadable')
            return original(value, pre_v1)

        with mock.patch.object(Chrome, 'shortcut_match_type', staticmethod(failing)):
            count, _ = self._parse()
        self.assertEqual(count, (1, 0, 2))

    def test_unreadable_time_stays_empty(self):
        row = MAIL[:12] + ('invalid',) + MAIL[13:]
        self._make(SCHEMA_V2, [row])
        _, rows = self._parse()
        self.assertIsNone(rows['mail'].timestamp)

    def test_jsonl_without_a_time(self):
        row = MAIL[:12] + (0,) + MAIL[13:]
        self._make(SCHEMA_V2, [row])
        _, rows = self._parse()
        self.assertIsNone(rows['mail'].timestamp)
        encoded = json.loads(json.dumps(rows['mail'], cls=HindsightEncoder))
        self.assertEqual(encoded['timestamp_desc'], 'Not a time')

    def test_jsonl_infinite_hits_are_text(self):
        # SQLite reads 1e999 in the INTEGER column as REAL infinity; strict JSON has no number for it.
        self._make(SCHEMA_V2, [MAIL[:13] + (1e999,), OCTOPUS[:13] + (-1e999,)])
        _, rows = self._parse()
        mail = json.loads(json.dumps(rows['mail'], cls=HindsightEncoder), parse_constant=self.fail)
        octopus = json.loads(json.dumps(rows['new octopus'], cls=HindsightEncoder),
                             parse_constant=self.fail)
        self.assertEqual(mail['number_of_hits'], 'Infinity')
        self.assertTrue(mail['message'].endswith('(times chosen: Infinity)'))
        self.assertEqual(octopus['number_of_hits'], '-Infinity')

    def test_jsonl_non_finite_value_in_any_field_is_text(self):
        # With a modified schema (no type on contents) a REAL can reach a text field too.
        self._make(SCHEMA_V2.replace('contents VARCHAR', 'contents'), [MAIL[:5] + (-1e999,) + MAIL[6:]])
        _, rows = self._parse()
        mail = json.loads(json.dumps(rows['mail'], cls=HindsightEncoder), parse_constant=self.fail)
        self.assertEqual(mail['contents'], '-Infinity')
        self.assertEqual(mail['number_of_hits'], 3)

    def test_too_large_time_stays_empty(self):
        # to_datetime would give year 9999 for this rather than failing.
        row = MAIL[:12] + (300000000000000000,) + MAIL[13:]
        self._make(SCHEMA_V2, [row])
        _, rows = self._parse()
        self.assertIsNone(rows['mail'].timestamp)

    def test_xlsx_text_transition_is_not_a_formula(self):
        self._make(SCHEMA_V2, [MAIL[:9] + ('{=1+1}',) + MAIL[10:]])
        self._parse()
        buffer = io.BytesIO()
        self._session_from_parsed().generate_excel(buffer)
        buffer.seek(0)
        timeline = openpyxl.load_workbook(buffer)['Timeline']
        written = [r for r in timeline.iter_rows(min_row=3, values_only=True) if r[0] == 'omnibox (shortcut)']
        self.assertEqual(written[0][16], '{=1+1}')

    def test_rows_read_before_a_read_error_are_kept(self):
        self._make(SCHEMA_V2, [MAIL, OCTOPUS])
        real_query = self.chrome._execute_compatible_query

        class FailingCursor:
            # Yields the first row, then fails as a corrupt later page would.
            def __init__(self, cursor):
                self.cursor = cursor
                self.connection = cursor.connection

            def __iter__(self):
                yield next(iter(self.cursor))
                raise sqlite3.DatabaseError('database disk image is malformed')

        @contextlib.contextmanager
        def failing_query(*args, **kwargs):
            with real_query(*args, **kwargs) as cursor:
                yield FailingCursor(cursor)

        with mock.patch.object(self.chrome, '_execute_compatible_query', failing_query):
            with self.assertRaises(sqlite3.DatabaseError):
                self.chrome.get_shortcuts(self.tmp, 'Shortcuts', [130])
        self.assertEqual([r.name for r in self.chrome.parsed_artifacts], ['mail'])

    def test_jsonl(self):
        self._make(SCHEMA_V2, [MAIL])
        _, rows = self._parse()
        encoded = json.loads(json.dumps(rows['mail'], cls=HindsightEncoder))
        self.assertEqual(encoded['data_type'], 'chrome:omnibox:shortcut')
        self.assertEqual(encoded['timestamp_desc'], 'Last Access Time')
        self.assertEqual(encoded['text'], 'mail')
        self.assertEqual(encoded['fill_into_edit'], 'https://mail.google.com')
        self.assertTrue(encoded['datetime'].startswith('2025-06-24T18:11:31'))
        self.assertEqual(encoded['message'], 'Omnibox text "mail" -> "https://mail.google.com" (times chosen: 3)')

    def test_null_values_stay_empty(self):
        # NULL text, fill_into_edit, url and hits: nothing is shown as "" or None.
        row = ('a3', None, None, None, 0, None, '0,0', None, '0,0', 1, 1, None, 13395262291071047, None)
        self._make(SCHEMA_V2, [row])
        _, rows = self._parse()
        item = rows[None]
        self.assertIsNone(item.text)
        self.assertEqual(item.value, 'match_type=history-url')
        encoded = json.loads(json.dumps(item, cls=HindsightEncoder))
        self.assertEqual(encoded['message'], 'Omnibox shortcut')

        buffer = io.BytesIO()
        session = self._session_from_parsed()
        session.generate_excel(buffer)
        buffer.seek(0)
        timeline = openpyxl.load_workbook(buffer)['Timeline']
        written = [r for r in timeline.iter_rows(min_row=3, values_only=True) if r[0] == 'omnibox (shortcut)']
        self.assertEqual([(None, None, 'match_type=history-url')], [(r[2], r[3], r[4]) for r in written])

    def _session(self):
        self._make(SCHEMA_V2, [MAIL, OCTOPUS])
        self._parse()
        return self._session_from_parsed()

    def _session_from_parsed(self):
        session = AnalysisSession.__new__(AnalysisSession)
        session.parsed_artifacts = self.chrome.parsed_artifacts
        session.parsed_storage = []
        session.parsed_extension_data = []
        session.parsed_sync_data = []
        session.preferences = []
        session.installed_extensions = None
        session.plugin_results = {}
        session.timezone = UTC
        session.artifact_filter = None
        return session

    def test_xlsx(self):
        buffer = io.BytesIO()
        self._session().generate_excel(buffer)
        buffer.seek(0)
        timeline = openpyxl.load_workbook(buffer)['Timeline']
        rows = [r for r in timeline.iter_rows(min_row=3, values_only=True) if r[0] == 'omnibox (shortcut)']
        self.assertEqual(len(rows), 2)
        mail = next(r for r in rows if r[3] == 'mail')
        self.assertTrue(str(mail[1]).startswith('2025-06-24 18:11:31'))
        self.assertEqual(mail[2], 'https://mail.google.com/')
        self.assertEqual(mail[4], MAIL_VALUE)
        self.assertTrue(mail[16].startswith('typed'))

    def test_sqlite(self):
        directory = tempfile.mkdtemp()
        try:
            db_path = os.path.join(directory, 'output.sqlite')
            self._session().generate_sqlite(db_path)
            con = sqlite3.connect(db_path)
            try:
                rows = con.execute(
                    "SELECT url, title, value, transition, timestamp FROM timeline WHERE type = 'omnibox (shortcut)' "
                    "ORDER BY title").fetchall()
            finally:
                con.close()
        finally:
            shutil.rmtree(directory, ignore_errors=True)

        self.assertEqual([r[1] for r in rows], ['mail', 'new octopus'])
        self.assertEqual(rows[0][2], MAIL_VALUE)
        self.assertTrue(rows[1][3].startswith('generated'))
        # ISO 8601 with the UTC offset, like every other timeline writer.
        self.assertEqual(rows[0][4], '2025-06-24T18:11:31.071047+00:00')


if __name__ == '__main__':
    unittest.main()
