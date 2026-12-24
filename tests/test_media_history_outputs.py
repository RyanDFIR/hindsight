import datetime
import json
import os
import sqlite3
import tempfile
import unittest

import openpyxl

from pyhindsight.analysis import AnalysisSession, HindsightEncoder
from pyhindsight.browsers.chrome import Chrome

INT64_MAX = 2 ** 63 - 1
INT64_MIN = -2 ** 63

# (duration_ms, position_ms) as stored, and how the message reports them
CASES = (
    ((600000, 300000), '0:05:00.000/0:10:00.000'),
    ((3600000, 1800000), '0:30:00.000/1:00:00.000'),
    ((0, 0), '0:00:00.000/0:00:00.000'),
    ((None, None), 'unknown/unknown'),
    ((INT64_MAX, 5000), '0:00:05.000/infinite'),
    ((5000, INT64_MAX), 'infinite/0:00:05.000'),
    ((INT64_MIN, 5000), '0:00:05.000/-infinite'),
    # More than a timedelta holds, but not one of Chromium's infinities
    ((INT64_MAX - 1, 5000), f'0:00:05.000/{INT64_MAX - 1} ms'),
    # An INTEGER column can still hold text or a blob
    (('', b'\x01'), "b'\\x01'/''"),
)

# (watch_time_s, source_title) as stored, and the start of the message
WATCHED = (
    ((0, 'v.example'), 'Watched 0:00:00 on v.example (ending at 0:00:01.000/0:00:02.000)'),
    ((None, 'v.example'), 'Watched for an unknown time on v.example (ending at 0:00:01.000/0:00:02.000)'),
    ((10, None), 'Watched 0:00:10 on https://w.example/2 (ending at 0:00:01.000/0:00:02.000)'),
    ((None, None), 'Watched for an unknown time on https://w.example/3 (ending at 0:00:01.000/0:00:02.000)'),
    (('', None), "Watched '' on https://w.example/4 (ending at 0:00:01.000/0:00:02.000)"),
    ((INT64_MAX, None), f'Watched {INT64_MAX} s on https://w.example/5 (ending at 0:00:01.000/0:00:02.000)'),
)


class TestMediaHistoryOutputs(unittest.TestCase):
    """Every output reports the media duration and position Chrome stored.

    Durations of 2,600,000 ms (43 minutes) or more used to be dropped, and a dropped,
    zero or NULL value put the text "None" in the message.
    """

    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as tmp:
            con = sqlite3.connect(os.path.join(tmp, 'Media History'))
            con.executescript('''
                CREATE TABLE playback (url TEXT, last_updated_time_s INTEGER, watch_time_s INTEGER,
                                       has_video INTEGER, has_audio INTEGER);
                CREATE TABLE playbackSession (last_updated_time_s INTEGER, title TEXT,
                                              source_title TEXT, duration_ms INTEGER, position_ms INTEGER);
            ''')
            for i, ((duration_ms, position_ms), _) in enumerate(CASES):
                updated = 13300000000 + i
                con.execute('INSERT INTO playback VALUES (?, ?, 10, 1, 1)', (f'https://v.example/{i}', updated))
                con.execute('INSERT INTO playbackSession VALUES (?, ?, ?, ?, ?)',
                            (updated, f'Video {i}', 'v.example', duration_ms, position_ms))
            for i, ((watch_time_s, source_title), _) in enumerate(WATCHED):
                updated = 13300001000 + i
                con.execute('INSERT INTO playback VALUES (?, ?, ?, 1, 1)',
                            (f'https://w.example/{i}', updated, watch_time_s))
                con.execute('INSERT INTO playbackSession VALUES (?, ?, ?, 2000, 1000)',
                            (updated, f'Watched {i}', source_title))
            # A playback with no matching session
            con.execute("INSERT INTO playback VALUES ('https://n.example/', 13300002000, 10, 1, 1)")
            con.commit()
            con.close()

            chrome = Chrome(tmp, version=[86], no_copy=True)
            chrome.get_media_history(tmp, 'Media History', [86], 'media (playback end)')

        session = AnalysisSession.__new__(AnalysisSession)
        session.parsed_artifacts = chrome.parsed_artifacts
        session.parsed_storage = []
        session.parsed_extension_data = []
        session.parsed_sync_data = []
        session.preferences = []
        session.installed_extensions = None
        session.plugin_results = {}
        session.timezone = datetime.timezone.utc
        session.artifact_filter = None
        cls.session = session
        cls.expected = {
            f'https://v.example/{i}': f'Watched 0:00:10 on v.example (ending at {ending}) '
                                      f'[has_video: 1; has_audio: 1]'
            for i, (_, ending) in enumerate(CASES)}
        cls.expected.update({
            f'https://w.example/{i}': f'{start} [has_video: 1; has_audio: 1]'
            for i, (_, start) in enumerate(WATCHED)})
        cls.expected['https://n.example/'] = (
            'Watched 0:00:10 on https://n.example/ [has_video: 1; has_audio: 1]')

    def test_jsonl_output(self):
        records = [json.loads(json.dumps(item, cls=HindsightEncoder))
                   for item in self.session.parsed_artifacts]
        self.assertEqual(self.expected, {r['url']: r['message'] for r in records})

    def test_sqlite_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'out.sqlite')
            self.session.generate_sqlite(path)
            con = sqlite3.connect(path)
            rows = dict(con.execute('SELECT url, value FROM timeline'))
            con.close()
        self.assertEqual(self.expected, rows)

    def test_xlsx_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'out.xlsx')
            self.session.generate_excel(path)
            sheet = openpyxl.load_workbook(path)['Timeline']
            rows = {row[2].value: row[4].value for row in sheet.iter_rows(min_row=3)}
        self.assertEqual(self.expected, rows)


if __name__ == '__main__':
    unittest.main()
