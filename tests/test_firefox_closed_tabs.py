"""A closed Firefox tab is one event: one Timeline row, its history kept as structure (#327).

Firefox saves a closed tab with one time, closedAt, and its whole back/forward history.
Hindsight used to date every page in that history to the close, so one close became a
Timeline row per page, each implying that page was open when the tab closed. Now only the
page showing at the close reaches the Timeline; the history goes on the Sessions sheet,
into the JSONL window records and into SQLite's session_tabs.

All data here is invented.
"""

import datetime
import io
import json
import logging
import os
import shutil
import sqlite3
import struct
import tempfile
import unittest

import openpyxl

from pyhindsight.analysis import AnalysisSession
from pyhindsight.browsers.firefox import Firefox

UTC = datetime.timezone.utc

CLOSED_A_MS = 1760000000000   # 2025-10-09T08:53:20Z
CLOSED_B_MS = 1760000600000   # ten minutes later
# Longer than the 500 characters the Sessions sheet cuts open tabs' URLs to.
LONG_URL = 'https://long.example/?q=' + 'x' * 600


def _jsonlz4(doc):
    """`doc` as a mozLz40 file: one LZ4 block made of literals only, which any LZ4
    decoder reads back unchanged."""
    data = json.dumps(doc).encode('utf-8')
    length = len(data)
    block = bytearray([min(length, 15) << 4])
    if length >= 15:
        rest = length - 15
        while rest >= 255:
            block.append(255)
            rest -= 255
        block.append(rest)
    block += data
    return b'mozLz40\x00' + struct.pack('<I', length) + bytes(block)


def _closed_tab_a():
    # Walks a shop and back: the index page is in its history twice. It was showing
    # product A (state.index 2, 1-based) when it closed.
    return {
        'closedAt': CLOSED_A_MS,
        'state': {
            'index': 2,
            'pinned': True,
            'entries': [
                {'url': 'https://shop.example/', 'title': 'Shop'},
                {'url': 'https://shop.example/product/a', 'title': 'Product A'},
                {'url': 'https://shop.example/', 'title': 'Shop'},
                {'url': 'https://shop.example/product/b', 'title': 'Product B'},
            ],
        },
    }


def _closed_tab_b():
    # Closed later, with no usable index: the last entry is what Firefox would restore.
    return {
        'closedAt': CLOSED_B_MS,
        'state': {'entries': [{'url': 'https://news.example/', 'title': 'News'},
                              {'url': 'https://news.example/story', 'title': 'Story'}]},
    }


def _undated_tab():
    return {'state': {'entries': [{'url': LONG_URL, 'title': 'Long'},
                                  {'url': 'https://undated.example/', 'title': 'Undated'}]}}


def _doc(closed_tabs):
    return {
        'selectedWindow': 1,
        'windows': [{
            'selected': 1,
            'tabs': [{'index': 1, 'lastAccessed': 1760000900000,
                      'entries': [{'url': 'https://open.example/', 'title': 'Open'}]}],
            '_closedTabs': closed_tabs,
        }],
    }


class _ProfileWithClosedTabs(unittest.TestCase):
    """Two snapshots of one window: the older holds tab A and an undated tab; the newer
    saved after tab B closed, which Firefox puts first, shifting the others down."""

    @classmethod
    def setUpClass(cls):
        cls.profile = tempfile.mkdtemp()
        backups = os.path.join(cls.profile, 'sessionstore-backups')
        os.mkdir(backups)
        with open(os.path.join(cls.profile, 'sessionstore.jsonlz4'), 'wb') as f:
            f.write(_jsonlz4(_doc([_closed_tab_a(), _undated_tab()])))
        with open(os.path.join(backups, 'recovery.jsonlz4'), 'wb') as f:
            f.write(_jsonlz4(_doc([_closed_tab_b(), _closed_tab_a(), _undated_tab()])))

        cls.ff = Firefox(cls.profile, no_copy=True, temp_dir=None, timezone=UTC)
        cls.ff.parsed_artifacts = []
        cls.ff.get_sessionstore(cls.profile)
        cls.closed_rows = sorted(
            (item for item in cls.ff.parsed_artifacts
             if item.row_type == 'session (closed tab)'),
            key=lambda item: item.timestamp)
        cls.structure = cls.ff.session_structure

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.profile, ignore_errors=True)

    def closed_tab(self, url):
        """The closed tab whose history includes `url`."""
        for tab_id in self.structure['closed_tabs']:
            if any(entry[0] == url for entry in self.structure['tab_nav_stacks'][tab_id].values()):
                return tab_id
        self.fail(f'no closed tab holds {url}')


class TestTheTimeline(_ProfileWithClosedTabs):

    def test_one_row_per_closed_tab_the_page_showing_when_it_closed(self):
        self.assertEqual(
            [('https://shop.example/product/a', 1,
              datetime.datetime(2025, 10, 9, 8, 53, 20, tzinfo=UTC)),
             ('https://news.example/story', 1,
              datetime.datetime(2025, 10, 9, 9, 3, 20, tzinfo=UTC))],
            [(item.url, item.nav_index, item.timestamp) for item in self.closed_rows])
        for item in self.closed_rows:
            self.assertEqual('closed', item.transition_type)

    def test_a_tab_saved_in_both_snapshots_is_one_row_naming_both(self):
        # Its position in _closedTabs moved when tab B closed, so it is recognised by
        # its close time and history instead.
        row_a = self.closed_rows[0]
        self.assertIn('sessionstore.jsonlz4', row_a.source_item)
        self.assertIn('recovery.jsonlz4', row_a.source_item)
        self.assertEqual(self.closed_tab('https://shop.example/product/a'), row_a.session_id)

    def test_a_tab_with_no_close_time_has_no_row(self):
        urls = {item.url for item in self.ff.parsed_artifacts}
        self.assertNotIn('https://undated.example/', urls)


class TestTheStructure(_ProfileWithClosedTabs):

    def test_every_closed_tab_keeps_its_whole_history(self):
        tab_a = self.closed_tab('https://shop.example/product/a')
        stack = self.structure['tab_nav_stacks'][tab_a]
        self.assertEqual(['https://shop.example/', 'https://shop.example/product/a',
                          'https://shop.example/', 'https://shop.example/product/b'],
                         [stack[i][0] for i in sorted(stack)])
        meta = self.structure['closed_tabs'][tab_a]
        self.assertEqual(1, meta['selected_nav_index'])
        self.assertEqual(datetime.datetime(2025, 10, 9, 8, 53, 20, tzinfo=UTC), meta['closed_at'])
        self.assertEqual(['current', 'recovery.jsonlz4'], meta['sources'])

    def test_a_tab_with_no_close_time_is_still_recorded(self):
        meta = self.structure['closed_tabs'][self.closed_tab('https://undated.example/')]
        self.assertIsNone(meta['closed_at'])

    def test_a_tab_with_no_close_time_is_not_matched_across_snapshots(self):
        # Nothing shows the undated tab in each snapshot is the same closure, so each
        # snapshot's is its own record, naming that snapshot alone.
        undated = [t['sources'] for t in self.structure['closed_tabs'].values()
                   if t['closed_at'] is None]
        self.assertEqual([['current'], ['recovery.jsonlz4']], undated)

    def test_dated_closed_tabs_recorded_once_each_beside_the_open_one(self):
        # A and B once each; the undated tab once per snapshot (see below).
        self.assertEqual(4, len(self.structure['closed_tabs']))
        self.assertEqual(['w0.t0'], list(self.structure['tabs']))
        self.assertNotIn('closed_tab_ids', self.structure)


class TestTheOutputs(_ProfileWithClosedTabs):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.directory = tempfile.mkdtemp()
        session = AnalysisSession()
        session.timezone = UTC
        session.parsed_artifacts = list(cls.ff.parsed_artifacts)
        session.session_structures = [{'profile': cls.profile, **cls.structure}]
        cls.session = session

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.directory, ignore_errors=True)
        super().tearDownClass()

    def test_jsonl_window_lists_its_closed_tabs_with_their_history(self):
        path = os.path.join(self.directory, 'report.jsonl')
        self.session.generate_jsonl(path)
        with open(path, encoding='utf-8') as f:
            windows = [r for r in map(json.loads, f) if r['data_type'] == 'firefox:session:window']
        self.assertEqual(1, len(windows))
        closed = windows[0]['closed_tabs']
        # Oldest close first, and the tab with no close time last.
        self.assertEqual(['https://shop.example/product/a', 'https://news.example/story',
                          'https://undated.example/', 'https://undated.example/'],
                         [tab['url'] for tab in closed])
        # Millisecond precision, as Firefox saves it.
        self.assertEqual('2025-10-09T08:53:20.000+00:00', closed[0]['closed_at'])
        self.assertNotIn('closed_at', closed[2])
        self.assertEqual([['current'], ['recovery.jsonlz4']],
                         [tab['seen_in'] for tab in closed[2:]])
        self.assertEqual(
            [{'nav_index': 0, 'url': 'https://shop.example/', 'title': 'Shop'},
             {'nav_index': 1, 'url': 'https://shop.example/product/a', 'title': 'Product A'},
             {'nav_index': 2, 'url': 'https://shop.example/', 'title': 'Shop'},
             {'nav_index': 3, 'url': 'https://shop.example/product/b', 'title': 'Product B'}],
            closed[0]['navigation'])
        # Only the open tab counts as one of the window's tabs; the message names both.
        # Pinned as Firefox saved it, and left out when it saved nothing.
        self.assertTrue(closed[0]['pinned'])
        self.assertNotIn('pinned', closed[1])
        self.assertEqual(1, windows[0]['tab_count'])
        self.assertIn('1 tab, 4 closed', windows[0]['message'])

    def test_sqlite_session_tabs_hold_the_closed_tabs(self):
        path = os.path.join(self.directory, 'report.sqlite')
        self.session.generate_sqlite(path)
        db = sqlite3.connect(path)
        try:
            # closed tells them apart on its own, with or without a close time.
            rows = db.execute('SELECT url, selected_nav_index, closed_at, navigation, pinned '
                              'FROM session_tabs WHERE closed = 1 ORDER BY rowid').fetchall()
            open_rows = db.execute('SELECT url, closed_at, navigation FROM session_tabs '
                                   'WHERE closed = 0').fetchall()
        finally:
            db.close()
        self.assertEqual(['https://shop.example/product/a', 'https://news.example/story',
                          'https://undated.example/', 'https://undated.example/'],
                         [row[0] for row in rows])
        self.assertEqual(1, rows[0][1])
        # The same text, and precision, as the JSONL close time.
        self.assertEqual('2025-10-09T08:53:20.000+00:00', rows[0][2])
        self.assertIsNone(rows[2][2])
        self.assertEqual([1, None, None, None], [row[4] for row in rows])
        self.assertEqual(4, len(json.loads(rows[0][3])))
        self.assertEqual([('https://open.example/', None, None)], open_rows)

    def test_sessions_sheet_lists_the_closed_tabs_and_their_history(self):
        buffer = io.BytesIO()
        self.session.generate_excel(buffer)
        buffer.seek(0)
        sheet = openpyxl.load_workbook(buffer)['Sessions']
        cells = [[cell for cell in row] for row in sheet.iter_rows(values_only=True)]
        text = [' | '.join('' if c is None else str(c) for c in row) for row in cells]
        closed_rows = [line for line in text if 'Closed ' in line]
        self.assertEqual(4, len(closed_rows))
        self.assertTrue(any('product/a' in line and 'Closed 2025-10-09' in line
                            for line in closed_rows))
        self.assertTrue(any('undated.example' in line and 'no time saved' in line
                            for line in closed_rows))
        # Tab A's history, beneath it, with the page showing at the close marked.
        self.assertTrue(any('product/b' in line for line in text))
        self.assertTrue(any('product/a' in line and '<< when closed' in line for line in text))
        # A closed tab's URL is written whole.
        self.assertTrue(any(LONG_URL in line for line in text))


class TestWalkingOneClosedTab(unittest.TestCase):

    def walk(self, closed):
        ff = Firefox(os.path.join('tests', 'fixtures', 'firefox'), no_copy=True,
                     temp_dir=None, timezone=UTC)
        structure = {'windows': {}, 'tabs': {}, 'tab_groups': {}, 'active_window': None,
                     'tab_current_urls': {}, 'tab_nav_stacks': {}, 'entries_seen': 0}
        results = []
        ff._walk_sessionstore(_doc([closed]), 'current', 'sessionstore.jsonlz4',
                              results, structure, {})
        return [r for r in results if r.row_type == 'session (closed tab)'], structure

    def test_history_positions_are_firefoxs_own_when_an_entry_has_no_url(self):
        closed = _closed_tab_a()
        closed['state']['entries'].insert(0, {'title': 'no url'})
        closed['state']['index'] = 3  # still product A, one position later
        rows, structure = self.walk(closed)
        self.assertEqual([('https://shop.example/product/a', 2)],
                         [(r.url, r.nav_index) for r in rows])
        stack = structure['tab_nav_stacks'][rows[0].session_id]
        self.assertEqual([1, 2, 3, 4], sorted(stack))

    def test_tabs_alike_closed_in_the_same_millisecond_stay_apart(self):
        # "Close other tabs" on three new-tab pages: same close time, same history. Each
        # is its own tab in every snapshot that holds them, and never merged.
        new_tab = {'closedAt': CLOSED_A_MS,
                   'state': {'entries': [{'url': 'about:newtab', 'title': 'New Tab'}]}}
        doc = _doc([dict(new_tab) for _ in range(3)])
        ff = Firefox(os.path.join('tests', 'fixtures', 'firefox'), no_copy=True,
                     temp_dir=None, timezone=UTC)
        structure = {'windows': {}, 'tabs': {}, 'tab_groups': {}, 'active_window': None,
                     'tab_current_urls': {}, 'tab_nav_stacks': {}, 'entries_seen': 0}
        results, seen_windows = [], {}
        for label in ('current', 'recovery.jsonlz4'):
            ff._walk_sessionstore(doc, label, label, results, structure, seen_windows)
        self.assertEqual(3, len(structure['closed_tabs']))
        rows = ff._collapse_duplicate_session_items(
            [r for r in results if r.row_type == 'session (closed tab)'])
        self.assertEqual(3, len(rows))
        for tab in structure['closed_tabs'].values():
            self.assertEqual(['current', 'recovery.jsonlz4'], tab['sources'])

    def walk_snapshots(self, snapshots):
        """Walk (label, doc) snapshots into one structure, as get_sessionstore does."""
        ff = Firefox(os.path.join('tests', 'fixtures', 'firefox'), no_copy=True,
                     temp_dir=None, timezone=UTC)
        structure = {'windows': {}, 'tabs': {}, 'tab_groups': {}, 'active_window': None,
                     'tab_current_urls': {}, 'tab_nav_stacks': {}, 'entries_seen': 0}
        results, seen_windows = [], {}
        for label, doc in snapshots:
            ff._walk_sessionstore(doc, label, label, results, structure, seen_windows)
        rows = ff._collapse_duplicate_session_items(
            [r for r in results if r.row_type == 'session (closed tab)'])
        return structure, rows

    def test_a_renumbered_closed_id_is_still_the_same_tab(self):
        # Firefox can renumber closedId between sessions; the tab is the same.
        first = dict(_closed_tab_a(), closedId=7)
        later = dict(_closed_tab_a(), closedId=0)
        structure, rows = self.walk_snapshots([('current', _doc([first])),
                                               ('upgrade.jsonlz4-1', _doc([later]))])
        self.assertEqual(1, len(structure['closed_tabs']))
        self.assertEqual(1, len(rows))

    def test_a_malformed_closed_id_or_close_time_does_not_stop_the_parse(self):
        odd_id = dict(_closed_tab_a(), closedId={'not': 'a number'})
        odd_time = dict(_closed_tab_b(), closedAt='yesterday')
        with self.assertLogs('pyhindsight', 'WARNING') as logs:
            structure, rows = self.walk_snapshots([('current', _doc([odd_id, odd_time]))])
        self.assertEqual(2, len(structure['closed_tabs']))
        # The odd close time: recorded with no time and no Timeline row, and said so.
        self.assertEqual(['https://shop.example/product/a'], [r.url for r in rows])
        self.assertIn("'yesterday'", logs.output[0])

    def test_a_close_time_out_of_range_is_no_close_time(self):
        for value in (1e100, 2 ** 62, -2 ** 62, float('nan'), float('inf')):
            with self.subTest(value=value):
                with self.assertLogs('pyhindsight', 'WARNING'):
                    structure, rows = self.walk_snapshots(
                        [('current', _doc([dict(_closed_tab_a(), closedAt=value)]))])
                self.assertEqual([None], [t['closed_at'] for t in structure['closed_tabs'].values()])
                self.assertEqual([], rows)

    def test_a_close_time_is_read_as_milliseconds_whatever_its_size(self):
        # 2001 and 2100: outside the years to_datetime would take as milliseconds.
        for value, expected in ((1000000000000, datetime.datetime(2001, 9, 9, 1, 46, 40, tzinfo=UTC)),
                                (4102444800000, datetime.datetime(2100, 1, 1, tzinfo=UTC))):
            with self.subTest(value=value):
                structure, rows = self.walk_snapshots(
                    [('current', _doc([dict(_closed_tab_a(), closedAt=value)]))])
                self.assertEqual([expected], [r.timestamp for r in rows])

    def test_tabs_alike_but_for_pinned_are_two_tabs(self):
        # The later snapshot keeps only the unpinned one: it is matched to that tab, not
        # to the pinned one that came first.
        pinned, unpinned = _closed_tab_a(), _closed_tab_a()
        del unpinned['state']['pinned']
        structure, rows = self.walk_snapshots([('current', _doc([pinned, unpinned])),
                                               ('recovery.jsonlz4', _doc([unpinned]))])
        sightings = sorted((t['pinned'] is True, t['sources'])
                           for t in structure['closed_tabs'].values())
        self.assertEqual([(False, ['current', 'recovery.jsonlz4']), (True, ['current'])],
                         sightings)

    def test_tabs_alike_but_for_the_page_showing_are_two_tabs(self):
        on_a = _closed_tab_a()
        on_b = _closed_tab_a()
        on_b['state']['index'] = 4
        structure, rows = self.walk_snapshots([('current', _doc([on_a, on_b]))])
        self.assertEqual(2, len(structure['closed_tabs']))
        self.assertEqual({'https://shop.example/product/a', 'https://shop.example/product/b'},
                         {r.url for r in rows})

    def test_a_tab_is_one_tab_when_its_window_changes_between_snapshots(self):
        # A tab opened in the window between snapshots gives the window a new id; the
        # closed tab is still one tab, listed under the window it was first seen in.
        later = _doc([_closed_tab_a()])
        later['windows'][0]['tabs'].append(
            {'index': 1, 'entries': [{'url': 'https://elsewhere.example/', 'title': 'Elsewhere'}]})
        structure, rows = self.walk_snapshots([('current', _doc([_closed_tab_a()])),
                                               ('recovery.jsonlz4', later)])
        self.assertEqual(['w0', 'w1'], sorted(structure['windows']))
        self.assertEqual([('w0', ['current', 'recovery.jsonlz4'])],
                         [(t['window_id'], t['sources'])
                          for t in structure['closed_tabs'].values()])
        self.assertEqual(1, len(rows))

    def test_an_index_out_of_range_falls_back_to_the_last_entry(self):
        closed = _closed_tab_a()
        closed['state']['index'] = 99
        rows, _ = self.walk(closed)
        self.assertEqual(['https://shop.example/product/b'], [r.url for r in rows])

    def test_an_index_at_an_entry_with_no_url_falls_back_and_is_logged(self):
        closed = _closed_tab_a()
        del closed['state']['entries'][1]['url']  # state.index is 2: this one
        with self.assertLogs('pyhindsight', 'DEBUG') as logs:
            rows, _ = self.walk(closed)
        self.assertEqual(['https://shop.example/product/b'], [r.url for r in rows])
        self.assertEqual(1, sum('state.index 2' in line for line in logs.output))

    def test_no_index_is_not_logged_as_a_bad_one(self):
        with self.assertLogs('pyhindsight', 'DEBUG') as logs:
            logging.getLogger('pyhindsight').debug('so assertLogs has something to catch')
            self.walk(_closed_tab_b())
        self.assertFalse([line for line in logs.output if 'state.index' in line])


if __name__ == '__main__':
    unittest.main()
