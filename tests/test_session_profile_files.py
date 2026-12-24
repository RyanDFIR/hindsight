"""The session files older Chromes kept in the profile itself, not in a Sessions folder."""

import datetime
import io
import json
import os
import shutil
import sqlite3
import struct
import tempfile
import unittest
from unittest import mock

import openpyxl

from pyhindsight import utils
from pyhindsight.analysis import AnalysisSession, HindsightEncoder
from pyhindsight.browsers.chrome import Chrome

UTC = datetime.timezone.utc
WHEN = datetime.datetime(2018, 4, 6, 12, 0, tzinfo=UTC)


def chrome_time(when):
    return (when - datetime.datetime(1601, 1, 1, tzinfo=UTC)) // datetime.timedelta(microseconds=1)


def pad(data):
    return data + b'\0' * (-len(data) % 4)


def string(text):
    return struct.pack('<I', len(text)) + pad(text.encode())


def string16(text):
    return struct.pack('<I', len(text)) + pad(text.encode('utf-16-le'))


def pickle(payload):
    return struct.pack('<I', len(payload)) + payload


def navigation(tab_id, index, url, when=WHEN):
    """The payload of an UpdateTabNavigation command, as Chrome 60 wrote it."""
    return pickle(
        struct.pack('<ii', tab_id, index) + string(url) + string16('title') + struct.pack('<iIII', 0, 1, 0, 0)
        + struct.pack('<iII', 0, 0, 0) + struct.pack('<q', chrome_time(when) if when else 0)
        + string16('') + struct.pack('<iii', 200, 0, 0))


def snss(*commands):
    return b'SNSS' + struct.pack('<I', 1) + b''.join(
        struct.pack('<HB', len(payload) + 1, command) + payload for command, payload in commands)


def session(url, window=1, tab=2):
    """A session file with one window that has one tab, on one page."""
    return snss((0, struct.pack('<II', window, tab)), (9, struct.pack('<Ii', window, 1)),
                (2, struct.pack('<Ii', tab, 0)), (6, navigation(tab, 0, url)), (7, struct.pack('<Ii', tab, 0)))


def closed_window(*window_type):
    """A tab restore Window command: ID, selected tab, tabs, time, bounds, state, workspace."""
    return pickle(struct.pack('<iiiq', 7, 0, 3, chrome_time(WHEN)) + struct.pack('<iiiii', 1, 2, 800, 600, 1)
                  + string('') + b''.join(struct.pack('<i', t) for t in window_type))


class ProfileSessionFiles(unittest.TestCase):
    def setUp(self):
        self.profile = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.profile, ignore_errors=True)

    def parse(self, **files):
        for name, data in files.items():
            path = os.path.join(self.profile, *name.replace('_', ' ').split('/'))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'wb') as f:
                f.write(data)
        self.chrome = Chrome(self.profile, version=[80], timezone=UTC, no_copy=True)
        self.result = self.chrome.get_profile_sessions(self.profile, [n.replace('_', ' ') for n in files])
        return self.chrome.parsed_artifacts

    def analysis_session(self):
        analysis = AnalysisSession()
        analysis.timezone = UTC
        analysis.absorb_browser_analysis(self.profile, self.chrome)
        return analysis

    def test_each_file_is_read(self):
        rows = self.parse(Current_Session=session('https://a.example/'), Last_Session=session('https://b.example/', 5, 6),
                          Current_Tabs=snss((1, navigation(8, 0, 'https://c.example/'))),
                          Last_Tabs=snss((1, navigation(9, 0, 'https://d.example/'))))
        self.assertEqual(
            [('Current Session', 'session (navigation)', 'https://a.example/', 1),
             ('Last Session', 'session (navigation)', 'https://b.example/', 5),
             ('Current Tabs', 'session (tab navigation)', 'https://c.example/', None),
             ('Last Tabs', 'session (tab navigation)', 'https://d.example/', None)],
            [(r.source_item, r.row_type, r.url, getattr(r, 'window_id', None)) for r in rows])
        self.assertEqual({WHEN}, {r.timestamp for r in rows})
        self.assertEqual((4, 0, 0), tuple(self.result))

    def test_entries_from_before_later_fields_were_added(self):
        # Chrome 31 stopped after the HTTP status: no referrer policy or extended map.
        whole = navigation(4, 0, 'https://a.example/')[4:]
        for missing, status in ((4, 200), (8, 200), (12, None)):
            with self.subTest(missing=missing):
                row, = self.parse(Last_Tabs=snss((1, pickle(whole[:-missing]))))
                self.assertEqual(('https://a.example/', WHEN, 4, status),
                                 (row.url, row.timestamp, row.session_id, row.http_status))
                self.assertEqual(0, self.result.unparsed_sources)

    def test_the_same_ids_in_two_files_are_not_the_same_tab(self):
        # Chrome gave out IDs from 1 in every run.
        self.parse(Current_Session=session('https://a.example/'), Last_Session=session('https://b.example/'))
        windows = [r for r in self.analysis_session().session_window_records()]
        self.assertEqual([(1, 'Current Session', ['https://a.example/']), (1, 'Last Session', ['https://b.example/'])],
                         [(w['window_id'], w['source_item'], [t['url'] for t in w['tabs']]) for w in windows])

    def test_xlsx_window_ids_and_sheet(self):
        # Tab 2 is in window 1 in one run, and in window 9 in the other.
        self.parse(Current_Session=session('https://a.example/', 1, 2), Last_Session=session('https://b.example/', 9, 2))
        buffer = io.BytesIO()
        self.analysis_session().generate_excel(buffer)
        buffer.seek(0)
        book = openpyxl.load_workbook(buffer)
        rows = [r for r in book['Timeline'].iter_rows(min_row=3, values_only=True) if r[0] == 'session (navigation)']
        self.assertEqual({('https://a.example/', 1, 2), ('https://b.example/', 9, 2)}, {(r[2], r[20], r[21]) for r in rows})
        headers = [r[0] for r in book['Sessions'].iter_rows(min_row=3, values_only=True) if r[0]]
        self.assertEqual(['Current Session', 'Last Session'], [h.rpartition(' | ')[2] for h in headers])
        self.assertTrue(all(': Popup |' in h for h in headers), headers)

    def test_sqlite_tells_the_files_apart(self):
        self.parse(Current_Session=session('https://a.example/'), Last_Session=session('https://b.example/'))
        path = os.path.join(self.profile, 'out.sqlite')
        self.analysis_session().generate_sqlite(path)
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        self.assertEqual(
            [('Current Session', 'https://a.example/', 'https://a.example/'),
             ('Last Session', 'https://b.example/', 'https://b.example/')],
            db.execute('SELECT w.source_item, s.url, t.url FROM session_windows w '
                       'JOIN session_tabs s USING (source_item, window_id) '
                       'JOIN timeline t USING (source_item, window_id) ORDER BY 1').fetchall())

    def test_the_current_page_of_a_tab_can_have_no_time(self):
        self.parse(Current_Session=snss(
            (0, struct.pack('<II', 1, 2)), (6, navigation(2, 0, 'https://first.example/')),
            (6, navigation(2, 1, 'https://current.example/', None)), (7, struct.pack('<Ii', 2, 1))))
        window, = self.analysis_session().session_window_records()
        tab, = window['tabs']
        self.assertEqual(('https://current.example/', 2), (tab['url'], tab['navigation_count']))
        # The window is dated by the page that has a time.
        self.assertEqual(WHEN.isoformat(), window['datetime'])

    def test_a_link_out_of_the_evidence_is_not_followed(self):
        def outside_link(path, roots):
            return (path, 'C:/elsewhere') if os.path.basename(path) == 'Last Session' else None

        with mock.patch.object(utils, 'outside_link', outside_link):
            rows = self.parse(Current_Session=session('https://a.example/'), Last_Session=session('https://b.example/'))
        self.assertEqual(['https://a.example/'], [r.url for r in rows])
        self.assertEqual((1, 1), (self.result.count, self.result.unparsed_sources))

    def test_something_that_is_not_a_file(self):
        os.mkdir(os.path.join(self.profile, 'Last Tabs'))
        self.parse(Current_Session=session('https://a.example/'))
        with mock.patch('builtins.open', side_effect=AssertionError('opened')):
            result = self.chrome.get_profile_sessions(self.profile, ['Last Tabs'])
        self.assertEqual((0, 1), (result.count, result.unparsed_sources))

    @unittest.skipUnless(hasattr(os, 'mkfifo'), 'named pipes need POSIX')
    def test_a_named_pipe_is_not_opened(self):
        os.mkfifo(os.path.join(self.profile, 'Last Tabs'))
        self.parse(Current_Session=session('https://a.example/'))
        result = self.chrome.get_profile_sessions(self.profile, ['Last Tabs', 'Current Session'])
        self.assertEqual((1, 1), (result.count, result.unparsed_sources))

    def whole_profile(self):
        """Parse the profile as a run does, with a Sessions folder and a file beside it."""
        os.makedirs(os.path.join(self.profile, 'Sessions'))
        with open(os.path.join(self.profile, 'Sessions', 'Session_1'), 'wb') as f:
            f.write(session('https://new.example/'))
        with open(os.path.join(self.profile, 'Current Session'), 'wb') as f:
            f.write(session('https://old.example/'))
        self.chrome = Chrome(self.profile, version=[80], timezone=UTC, no_copy=True, temp_dir=self.profile + '-temp')
        self.addCleanup(shutil.rmtree, self.profile + '-temp', ignore_errors=True)
        self.chrome.parse_profile()
        return sorted(r.url for r in self.chrome.parsed_artifacts if r.row_type == 'session (navigation)')

    def test_beside_a_sessions_folder(self):
        # A profile from about when Chrome moved them (version 86) can have both.
        self.assertEqual(['https://new.example/', 'https://old.example/'], self.whole_profile())
        self.assertEqual([None, 'Current Session'],
                         [s.get('source_file') for s in self.analysis_session().session_structures])

    def test_beside_a_sessions_folder_that_cannot_be_read(self):
        with mock.patch.object(Chrome, 'get_sessions', side_effect=PermissionError('no')):
            self.assertEqual(['https://old.example/'], self.whole_profile())

    def test_beside_a_sessions_folder_with_a_link_out_of_the_evidence(self):
        def outside_links(path, roots, unreadable=None):
            return [(path, 'C:/elsewhere')] if os.path.basename(path) == 'Sessions' else []

        with mock.patch.object(utils, 'outside_links', outside_links):
            self.assertEqual(['https://old.example/'], self.whole_profile())

    def test_a_navigation_with_no_time(self):
        row, = self.parse(Last_Tabs=snss((1, navigation(9, 0, 'https://d.example/', None))))
        self.assertIsNone(row.timestamp)
        encoded = json.loads(json.dumps(row, cls=HindsightEncoder))
        self.assertEqual('Not a time', encoded['timestamp_desc'])

    def test_a_closed_window_with_and_without_a_type(self):
        # Chrome 104 added the type.
        old, new = self.parse(Last_Tabs=snss((9, closed_window()), (9, closed_window(1))))
        self.assertEqual({'session (closed window)'}, {old.row_type, new.row_type})
        self.assertEqual((WHEN, None, 3), (old.timestamp, old.window_type, old.window_tab_count))
        self.assertNotIn('Type', old.value)
        self.assertEqual('Popup', new.window_type)


if __name__ == '__main__':
    unittest.main()
