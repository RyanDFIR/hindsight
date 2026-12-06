import os
import sqlite3
import tempfile
import unittest

from pyhindsight.browsers.chrome import Chrome


class TestHistorySessionIds(unittest.TestCase):
    """-1 in context_annotations.tab_id / window_id means "not set", not a real ID.

    Chrome writes -1 when a visit had no valid SessionID, and rows written before the
    columns existed get the column default of -1. None of the corpus profiles has such a
    row, so this builds a minimal History database with one.
    """

    def _visits(self, context_rows):
        with tempfile.TemporaryDirectory() as tmp:
            conn = sqlite3.connect(os.path.join(tmp, 'History'))
            conn.executescript('''
                CREATE TABLE urls(id INTEGER PRIMARY KEY, url LONGVARCHAR, title LONGVARCHAR,
                    visit_count INTEGER, typed_count INTEGER, last_visit_time INTEGER, hidden INTEGER);
                CREATE TABLE visits(id INTEGER PRIMARY KEY, url INTEGER, visit_time INTEGER,
                    from_visit INTEGER, transition INTEGER, visit_duration INTEGER,
                    is_known_to_sync BOOLEAN, originator_cache_guid TEXT, opener_visit INTEGER);
                CREATE TABLE visit_source(id INTEGER PRIMARY KEY, source INTEGER);
                CREATE TABLE content_annotations(visit_id INTEGER PRIMARY KEY, categories VARCHAR,
                    entities VARCHAR);
                CREATE TABLE context_annotations(visit_id INTEGER PRIMARY KEY, response_code INTEGER,
                    tab_id INTEGER DEFAULT -1, window_id INTEGER DEFAULT -1);
                CREATE TABLE clusters(cluster_id INTEGER PRIMARY KEY, label VARCHAR);
                CREATE TABLE clusters_and_visits(cluster_id INTEGER, visit_id INTEGER);
            ''')
            for visit_id, tab_id, window_id in context_rows:
                conn.execute('INSERT INTO urls VALUES (?, ?, ?, 1, 0, ?, 0)',
                             (visit_id, f'https://example.com/{visit_id}', 'Example', 13300000000000000))
                conn.execute('INSERT INTO visits VALUES (?, ?, ?, 0, 805306368, 0, 0, \'\', 0)',
                             (visit_id, visit_id, 13300000000000000 + visit_id))
                conn.execute('INSERT INTO context_annotations VALUES (?, 200, ?, ?)',
                             (visit_id, tab_id, window_id))
            conn.commit()
            conn.close()

            chrome = Chrome(tmp, version=[107], no_copy=True)
            chrome.get_history(tmp, 'History', chrome.version, 'url')
        return {item.visit_id: item for item in chrome.parsed_artifacts}

    def test_minus_one_becomes_none(self):
        visit = self._visits([(1, -1, -1)])[1]
        self.assertIsNone(visit.tab_id)
        self.assertIsNone(visit.window_id)

    def test_real_ids_are_kept(self):
        visits = self._visits([(1, 1234, 5678), (2, 0, 0), (3, 42, -1)])
        self.assertEqual((1234, 5678), (visits[1].tab_id, visits[1].window_id))
        self.assertEqual((0, 0), (visits[2].tab_id, visits[2].window_id))
        self.assertEqual((42, None), (visits[3].tab_id, visits[3].window_id))


if __name__ == '__main__':
    unittest.main()
