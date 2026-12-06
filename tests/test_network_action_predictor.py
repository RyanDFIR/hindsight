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

# The table as Chrome creates it (chrome/browser/predictors/autocomplete_action_predictor_table.cc).
SCHEMA = '''CREATE TABLE network_action_predictor (
    id TEXT PRIMARY KEY, user_text TEXT, url TEXT, number_of_hits INTEGER, number_of_misses INTEGER)'''

# Modeled on bf4sa_2025_bob-1/Default: "mail" typed a letter at a time and the Gmail
# suggestion taken three times, plus a suggestion that was shown and never taken.
ROWS = [
    ('a1', 'm', 'https://mail.google.com/', 3, 0),
    ('a2', 'mail', 'https://mail.google.com/', 3, 0),
    ('a3', 'aq', 'https://mail.google.com/', 0, 1),
]


class TestNetworkActionPredictor(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.chrome = Chrome(self.tmp, version=[130], no_copy=True)
        con = sqlite3.connect(os.path.join(self.tmp, 'Network Action Predictor'))
        con.execute(SCHEMA)
        con.executemany('INSERT INTO network_action_predictor VALUES (?, ?, ?, ?, ?)', ROWS)
        con.commit()
        con.close()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def _parse(self):
        count = self.chrome.get_network_action_predictor(self.tmp, 'Network Action Predictor', [130])
        return count, {(r.name, r.url): r for r in self.chrome.parsed_artifacts}

    def test_rows(self):
        count, rows = self._parse()
        self.assertEqual(count, 3)

        mail = rows[('mail', 'https://mail.google.com/')]
        self.assertEqual(mail.row_type, 'omnibox (prediction)')
        self.assertIsNone(mail.timestamp)
        self.assertEqual(mail.value, 'hits: 3, misses: 0')
        self.assertEqual((mail.number_of_hits, mail.number_of_misses), (3, 0))
        self.assertEqual(mail.source_item, 'Network Action Predictor')
        # Core parsers leave interpretation to plugins.
        self.assertIsNone(mail.interpretation)

        passed_over = rows[('aq', 'https://mail.google.com/')]
        self.assertEqual(passed_over.value, 'hits: 0, misses: 1')

    def test_missing_table_is_a_failed_artifact(self):
        os.remove(os.path.join(self.tmp, 'Network Action Predictor'))
        sqlite3.connect(os.path.join(self.tmp, 'Network Action Predictor')).close()
        self.assertIsNone(
            self.chrome.get_network_action_predictor(self.tmp, 'Network Action Predictor', [130]))

    def test_jsonl(self):
        _, rows = self._parse()
        encoded = json.loads(json.dumps(rows[('mail', 'https://mail.google.com/')], cls=HindsightEncoder))
        self.assertEqual(encoded['data_type'], 'chrome:omnibox:prediction')
        self.assertEqual(encoded['timestamp_desc'], 'Not a time')
        self.assertEqual(encoded['user_text'], 'mail')
        self.assertEqual(encoded['number_of_hits'], 3)
        self.assertEqual(encoded['number_of_misses'], 0)
        self.assertIn('Omnibox text "mail" -> https://mail.google.com/', encoded['message'])

    def _session(self):
        self._parse()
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
        rows = [r for r in timeline.iter_rows(min_row=3, values_only=True) if r[0] == 'omnibox (prediction)']
        self.assertEqual(len(rows), 3)
        mail = next(r for r in rows if r[3] == 'mail')
        self.assertIsNone(mail[1])  # no time recorded
        self.assertEqual(mail[2], 'https://mail.google.com/')
        self.assertEqual(mail[4], 'hits: 3, misses: 0')

    def test_sqlite(self):
        directory = tempfile.mkdtemp()
        try:
            db_path = os.path.join(directory, 'output.sqlite')
            self._session().generate_sqlite(db_path)
            con = sqlite3.connect(db_path)
            try:
                rows = con.execute(
                    "SELECT timestamp, url, title, value FROM timeline WHERE type = 'omnibox (prediction)' "
                    "ORDER BY title").fetchall()
            finally:
                con.close()
        finally:
            shutil.rmtree(directory, ignore_errors=True)

        self.assertEqual(len(rows), 3)
        self.assertIn((None, 'https://mail.google.com/', 'mail', 'hits: 3, misses: 0'), rows)

    def test_null_values_stay_empty(self):
        con = sqlite3.connect(os.path.join(self.tmp, 'Network Action Predictor'))
        con.execute("INSERT INTO network_action_predictor VALUES ('n1', NULL, 'https://example.com/', NULL, 2)")
        con.execute("INSERT INTO network_action_predictor VALUES ('n2', 'ex', NULL, NULL, NULL)")
        con.commit()
        con.close()

        count, rows = self._parse()
        self.assertEqual(count, 5)
        no_text = rows[(None, 'https://example.com/')]
        self.assertIsNone(no_text.user_text)
        self.assertIsNone(no_text.number_of_hits)
        self.assertEqual(no_text.number_of_misses, 2)
        self.assertEqual(no_text.value, 'misses: 2')
        no_text_message = json.loads(json.dumps(no_text, cls=HindsightEncoder))['message']
        self.assertEqual(no_text_message, 'Omnibox prediction -> https://example.com/ (misses: 2)')

        no_counts = rows[('ex', None)]
        self.assertIsNone(no_counts.value)
        encoded = json.loads(json.dumps(no_counts, cls=HindsightEncoder))
        self.assertNotIn('number_of_hits', encoded)
        self.assertNotIn('number_of_misses', encoded)
        self.assertEqual(encoded['message'], 'Omnibox text "ex"')

        buffer = io.BytesIO()
        session = self._session()
        session.generate_excel(buffer)
        buffer.seek(0)
        timeline = openpyxl.load_workbook(buffer)['Timeline']
        written = [r for r in timeline.iter_rows(min_row=3, values_only=True) if r[0] == 'omnibox (prediction)']
        self.assertIn(('ex', None, None), [(r[3], r[2], r[4]) for r in written])
        self.assertIn((None, 'https://example.com/', 'misses: 2'), [(r[3], r[2], r[4]) for r in written])

    def test_rows_read_before_an_error_are_delivered(self):
        def failing_rows():
            yield {'user_text': 'm', 'url': 'https://mail.google.com/', 'number_of_hits': 3, 'number_of_misses': 0}
            raise sqlite3.DatabaseError('database disk image is malformed')

        @contextlib.contextmanager
        def fake_query(*args, **kwargs):
            yield failing_rows()

        with mock.patch.object(self.chrome, '_execute_compatible_query', fake_query):
            with self.assertRaises(sqlite3.DatabaseError):
                self.chrome.get_network_action_predictor(self.tmp, 'Network Action Predictor', [130])
        self.assertEqual([(r.name, r.url) for r in self.chrome.parsed_artifacts],
                         [('m', 'https://mail.google.com/')])


if __name__ == '__main__':
    unittest.main()
