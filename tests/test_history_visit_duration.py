import datetime
import os
import sqlite3
import tempfile
import unittest

import openpyxl

from pyhindsight.analysis import AnalysisSession
from pyhindsight.browsers.chrome import Chrome

UTC = datetime.timezone.utc


class TestHistoryVisitDuration(unittest.TestCase):
    """A visit with no recorded duration has no Visit Duration, not the text "None".

    Chrome writes 0 for a visit whose time on the page was never measured, which is
    most of the visits in a profile. The duration was turned into text before the
    emptiness check, so the SQLite and XLSX outputs carried the string "None" for them.
    """

    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as tmp:
            conn = sqlite3.connect(os.path.join(tmp, 'History'))
            conn.executescript('''
                CREATE TABLE urls(id INTEGER PRIMARY KEY, url LONGVARCHAR, title LONGVARCHAR,
                    visit_count INTEGER, typed_count INTEGER, last_visit_time INTEGER, hidden INTEGER);
                CREATE TABLE visits(id INTEGER PRIMARY KEY, url INTEGER, visit_time INTEGER,
                    from_visit INTEGER, transition INTEGER, visit_duration INTEGER,
                    is_known_to_sync BOOLEAN, originator_cache_guid TEXT, opener_visit INTEGER);
                CREATE TABLE visit_source(id INTEGER PRIMARY KEY, source INTEGER);
            ''')
            for visit_id, duration in ((1, 0), (2, 1500000)):
                conn.execute('INSERT INTO urls VALUES (?, ?, ?, 1, 0, ?, 0)',
                             (visit_id, f'https://example.com/{visit_id}', 'Example', 13300000000000000))
                conn.execute('INSERT INTO visits VALUES (?, ?, ?, 0, 805306368, ?, 0, \'\', 0)',
                             (visit_id, visit_id, 13300000000000000 + visit_id, duration))
            conn.commit()
            conn.close()

            chrome = Chrome(tmp, version=[107], no_copy=True)
            chrome.get_history(tmp, 'History', chrome.version, 'url')

        cls.items = {item.visit_id: item for item in chrome.parsed_artifacts}
        session = AnalysisSession.__new__(AnalysisSession)
        session.parsed_artifacts = chrome.parsed_artifacts
        session.parsed_storage = []
        session.parsed_extension_data = []
        session.parsed_sync_data = []
        session.preferences = []
        session.installed_extensions = None
        session.plugin_results = {}
        session.timezone = UTC
        session.artifact_filter = None
        cls.session = session

    def test_item_without_duration_has_none(self):
        self.assertIsNone(self.items[1].visit_duration)
        self.assertEqual('0:00:01.500000', self.items[2].visit_duration)

    def test_sqlite_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'out.sqlite')
            self.session.generate_sqlite(path)
            con = sqlite3.connect(path)
            rows = dict(con.execute('SELECT visit_id, visit_duration FROM timeline'))
            con.close()
        self.assertEqual({1: None, 2: '0:00:01.500000'}, rows)

    def test_xlsx_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'out.xlsx')
            self.session.generate_excel(path)
            sheet = openpyxl.load_workbook(path)['Timeline']
            values = [row[12].value for row in sheet.iter_rows(min_row=2)]
        self.assertNotIn('None', values)


if __name__ == '__main__':
    unittest.main()
