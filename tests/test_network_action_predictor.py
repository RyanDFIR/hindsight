import datetime
import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest

import openpyxl

from pyhindsight.analysis import AnalysisSession, HindsightEncoder
from pyhindsight.browsers.chrome import Chrome

UTC = datetime.timezone.utc

# The table as Chrome creates it (chrome/browser/predictors/autocomplete_action_predictor_table.cc).
SCHEMA = '''CREATE TABLE network_action_predictor (
    id TEXT PRIMARY KEY, user_text TEXT, url TEXT, number_of_hits INTEGER, number_of_misses INTEGER)'''

# Shaped like bf4sa_2025_bob-1/Default: "mail" typed a letter at a time and the Gmail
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
        self.assertIn('opened 3 time(s), passed over 0 time(s)', mail.interpretation)
        self.assertTrue(mail.interpretation.endswith(
            "Chrome deletes rows whose URL is not in History each time it starts."))

        passed_over = rows[('aq', 'https://mail.google.com/')]
        self.assertIn('opened 0 time(s), passed over 1 time(s)', passed_over.interpretation)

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


if __name__ == '__main__':
    unittest.main()
