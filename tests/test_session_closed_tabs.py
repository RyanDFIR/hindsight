import datetime
import json
import os
import re
import shutil
import sqlite3
import struct
import tempfile
import unittest
import zipfile

from pyhindsight.browsers.chrome import Chrome
from tests.test_session_windows import _session

UTC = datetime.timezone.utc

# A Webkit timestamp (microseconds since 1601) in 2025, for TabClosed's close time.
CLOSE_TIME = 13395345000000000


def _command(cmd_id, payload):
    body = bytes([cmd_id]) + payload
    return struct.pack('<H', len(body)) + body


def set_tab_window(window_id, tab_id):
    return _command(0, struct.pack('<II', window_id, tab_id))


def set_tab_index(tab_id, index):
    return _command(2, struct.pack('<Ii', tab_id, index))


def set_selected_tab(window_id, index):
    return _command(8, struct.pack('<Ii', window_id, index))


def set_window_bounds(window_id):
    return _command(14, struct.pack('<Iiiiii', window_id, 0, 0, 908, 607, 1))


def navigation(tab_id, index, url, timestamp):
    """UpdateTabNavigation, with the fields ccl needs."""
    def string(raw, width):
        return struct.pack('<i', len(raw) // width) + raw + bytes(-len(raw) % 4)

    body = (struct.pack('<ii', tab_id, index) + string(url.encode(), 1)
            + string('Page'.encode('utf-16-le'), 2) + string(b'', 1) + struct.pack('<i', 0)
            + struct.pack('<i', 0) + string(b'', 1) + struct.pack('<i', 0) + string(b'', 1)
            + struct.pack('<i', 0) + struct.pack('<q', timestamp) + string(b'', 2)
            + struct.pack('<iii', 200, 0, 0))
    return _command(6, struct.pack('<I', len(body)) + body)


def tab_closed(tab_id):
    return _command(16, struct.pack('<I4xq', tab_id, CLOSE_TIME))


def window_closed(window_id, close_time=CLOSE_TIME):
    return _command(17, struct.pack('<I4xq', window_id, close_time))


class SessionFileTestCase(unittest.TestCase):
    def setUp(self):
        self.profile = tempfile.mkdtemp()
        os.mkdir(os.path.join(self.profile, 'Sessions'))

    def tearDown(self):
        shutil.rmtree(self.profile, ignore_errors=True)

    def _parse(self, *commands, earlier=None):
        files = {'Session_13395344959218906': commands}
        if earlier:
            files['Session_13395300000000000'] = earlier
        for name, file_commands in files.items():
            with open(os.path.join(self.profile, 'Sessions', name), 'wb') as f:
                f.write(b'SNSS' + struct.pack('<I', 3))
                for command in file_commands:
                    f.write(command)
        chrome = Chrome(self.profile, timezone=UTC, no_copy=True)
        chrome.get_sessions(self.profile, 'Sessions')
        self.rows = chrome.parsed_artifacts
        return chrome.session_structure

    def _windows(self, structure):
        session = _session()
        session.session_structures = [{'profile': self.profile, **structure}]
        return {w['window_id']: w for w in session.session_window_records()}


class TestClosedSessionTabs(SessionFileTestCase):
    """A tab closed during the session is no longer in its window.

    Chrome records the close with TabClosed and renumbers the tabs that are left with
    SetTabIndexInWindow; it never says the closed tab left the window. Before this was
    handled, the closed tab stayed listed, sharing its old index with whichever open tab
    took it, so a window showed two tabs at index 0, both selected, and too many tabs.
    The sequence below is the one seen in the bf4sa_2025_bob-1 Default profile.
    """

    def _close_the_first_of_three(self):
        return self._parse(
            set_tab_window(7, 1), set_tab_window(7, 2), set_tab_window(7, 3),
            set_tab_index(1, 0), set_tab_index(2, 1), set_tab_index(3, 2),
            set_selected_tab(7, 0),
            tab_closed(1),
            set_tab_index(2, 0), set_tab_index(3, 1),
            set_selected_tab(7, 0),
        )

    def test_a_closed_tab_is_left_out_of_its_window(self):
        window = self._windows(self._close_the_first_of_three())[7]
        self.assertEqual([2, 3], [t['tab_id'] for t in window['tabs']])
        self.assertEqual(2, window['tab_count'])
        self.assertEqual([0, 1], [t['index'] for t in window['tabs']])

    def test_only_the_open_tab_at_the_selected_index_is_selected(self):
        window = self._windows(self._close_the_first_of_three())[7]
        self.assertEqual([2], [t['tab_id'] for t in window['tabs'] if t['selected']])

    def test_the_closed_tab_keeps_its_window_for_its_timeline_rows(self):
        # The "tab closed" row still names the window it was closed from.
        tab = self._close_the_first_of_three()['tabs'][1]
        self.assertTrue(tab['closed'])
        self.assertEqual(7, tab['window_id'])

    def test_a_tab_placed_in_a_window_again_is_open(self):
        structure = self._parse(
            set_tab_window(7, 1), set_tab_index(1, 0),
            tab_closed(1),
            set_tab_window(8, 1), set_tab_index(1, 0),
        )
        windows = self._windows(structure)
        self.assertEqual([1], [t['tab_id'] for t in windows[8]['tabs']])
        self.assertEqual([], windows[7]['tabs'])

    def test_closed_tabs_are_left_out_of_the_jsonl_window_records(self):
        session = _session()
        session.session_structures = [{'profile': self.profile, **self._close_the_first_of_three()}]
        path = os.path.join(self.profile, 'report.jsonl')
        session.generate_jsonl(path)
        with open(path, encoding='utf-8') as f:
            windows = [json.loads(line) for line in f
                       if '"chrome:session:window"' in line]
        self.assertEqual([[2, 3]], [[t['tab_id'] for t in w['tabs']] for w in windows])


class TestClosedSessionWindows(SessionFileTestCase):
    """A window whose tabs were all closed keeps its time, and says it was closed.

    Chrome writes TabClosed for each tab of a closing window, then WindowClosed. It holds
    WindowClosed back for its last window.
    """

    LAST_NAVIGATION = CLOSE_TIME - 60_000_000
    NAVIGATED_AT = '2025-06-25T17:09:00+00:00'
    CLOSED_AT = '2025-06-25T17:10:00.000000+00:00'

    def _open(self, window_id, tab_id, navigated=LAST_NAVIGATION):
        return (set_tab_window(window_id, tab_id), set_tab_index(tab_id, 0), set_window_bounds(window_id),
                set_selected_tab(window_id, 0), navigation(tab_id, 0, 'https://example.test/', navigated))

    def test_a_closed_window_is_marked_and_dated(self):
        window = self._windows(self._parse(
            *self._open(7, 1), *self._open(8, 2), tab_closed(2), window_closed(8)))[8]
        self.assertTrue(window['closed'])
        self.assertEqual(self.CLOSED_AT, window['closed_at'])
        self.assertEqual('Last Navigation Time', window['timestamp_desc'])
        self.assertEqual(self.NAVIGATED_AT, window['datetime'])
        self.assertEqual(0, window['tab_count'])
        self.assertTrue(window['message'].endswith('0 tabs [Closed]'), window['message'])

    def test_an_impossible_close_time_does_not_stop_the_file(self):
        windows = self._windows(self._parse(
            *self._open(7, 1), *self._open(8, 2), tab_closed(2), window_closed(8, 2 ** 63 - 1),
            set_window_bounds(9)))
        self.assertTrue(windows[8]['closed'])
        self.assertNotIn('closed_at', windows[8])
        self.assertIn(9, windows)

    def test_a_small_close_time_is_not_taken_for_unix_seconds(self):
        window = self._windows(self._parse(
            *self._open(7, 1), *self._open(8, 2), tab_closed(2), window_closed(8, 1_000_000)))[8]
        self.assertTrue(window['closed_at'].startswith('1601-01-01T00:00:01'), window['closed_at'])
        # The Timeline's row for the same record says the same.
        row, = (r for r in self.rows if r.row_type == 'session (window closed)')
        self.assertEqual(window['closed_at'], row.timestamp.isoformat())

    def test_a_later_close_with_no_time_does_not_keep_the_earlier_one(self):
        window = self._windows(self._parse(
            *self._open(7, 1), *self._open(8, 2), tab_closed(2), window_closed(8), window_closed(8, 0)))[8]
        self.assertTrue(window['closed'])
        self.assertNotIn('closed_at', window)

    def test_other_windows_stay_open(self):
        window = self._windows(self._parse(
            *self._open(7, 1), *self._open(8, 2), tab_closed(2), window_closed(8)))[7]
        self.assertFalse(window['closed'])
        self.assertNotIn('closed_at', window)

    def test_the_last_window_has_no_recorded_close(self):
        window = self._windows(self._parse(*self._open(7, 1), tab_closed(1)))[7]
        self.assertFalse(window['closed'])
        self.assertEqual(self.NAVIGATED_AT, window['datetime'])
        self.assertTrue(window['message'].endswith('0 tabs [All tabs closed]'), window['message'])

    def test_a_tab_placed_in_a_closed_window_opens_it(self):
        window = self._windows(self._parse(
            *self._open(8, 2), tab_closed(2), window_closed(8), *self._open(8, 3)))[8]
        self.assertFalse(window['closed'])
        self.assertNotIn('closed_at', window)

    def test_an_id_used_again_does_not_close_another_runs_window(self):
        # Seen in a Chrome 88 profile: both runs had a window 1, and only the second's closed.
        window = self._windows(self._parse(
            *self._open(1, 2), tab_closed(2), window_closed(1),
            earlier=(*self._open(1, 2), *self._open(1, 36))))[1]
        self.assertFalse(window['closed'])
        self.assertEqual([36], [t['tab_id'] for t in window['tabs']])

    def test_a_closed_tab_with_the_latest_navigation_dates_its_window(self):
        window = self._windows(self._parse(
            *self._open(7, 1, self.LAST_NAVIGATION - 60_000_000), *self._open(7, 2), tab_closed(2)))[7]
        self.assertEqual(self.NAVIGATED_AT, window['datetime'])
        self.assertNotIn('closed]', window['message'])

    def test_the_sessions_sheet_says_which_windows_were_closed(self):
        session = _session()
        session.session_structures = [{'profile': self.profile, **self._parse(
            *self._open(7, 1), *self._open(8, 2), tab_closed(2), window_closed(8),
            *self._open(9, 3), tab_closed(3))}]
        path = os.path.join(self.profile, 'report.xlsx')
        with open(path, 'wb') as f:
            session.generate_excel(f)
        with zipfile.ZipFile(path) as z:
            strings = re.findall(r'<t[^>]*>(Window \d+: [^<]*)</t>', z.read('xl/sharedStrings.xml').decode())
        headings = {re.match(r'Window (\d+)', s).group(1): s for s in strings}
        self.assertNotIn('losed', headings['7'])
        self.assertIn(' [Closed 2025-06-25 17:10:00', headings['8'])
        self.assertTrue(headings['9'].endswith(' [All tabs closed]'), headings['9'])

    def test_sqlite_says_which_windows_were_closed(self):
        session = _session()
        session.session_structures = [{'profile': self.profile, **self._parse(
            *self._open(7, 1), *self._open(8, 2), tab_closed(2), window_closed(8))}]
        path = os.path.join(self.profile, 'report.sqlite')
        session.generate_sqlite(path)
        db = sqlite3.connect(path)
        try:
            rows = db.execute('SELECT window_id, closed, closed_at, timestamp FROM session_windows '
                              'ORDER BY window_id').fetchall()
        finally:
            db.close()
        self.assertEqual([('7', 0, None, self.NAVIGATED_AT),
                          ('8', 1, self.CLOSED_AT, self.NAVIGATED_AT)], rows)


if __name__ == '__main__':
    unittest.main()
