"""Records from the hour that repeats when clocks go back sort by when they happened.

Parsers convert every time into the run's chosen timezone, one ZoneInfo object, and
Python compares two datetimes that share a tzinfo by their clock reading alone, ignoring
fold. In America/New_York on 2024-11-03 the clocks read 01:00-02:00 twice: first in EDT
(UTC-4), then in EST (UTC-5). Compared as they are, 01:10 EST (06:10 UTC) sorts before
01:50 EDT (05:50 UTC), though it happened twenty minutes later.

Python also never counts a time in the repeated hour equal to the same instant in
another zone, so the asserts below compare instants via astimezone(UTC).
"""

import datetime
import io
import json
import os
import shutil
import tempfile
import unittest
import zoneinfo

import openpyxl

from pyhindsight.analysis import AnalysisSession
from pyhindsight.browsers.firefox import Firefox
from pyhindsight.browsers.webbrowser import WebBrowser, timeline_sort_key
from tests.test_firefox_closed_tabs import _jsonlz4
from tests.test_session_windows import _session

UTC = datetime.timezone.utc
NEW_YORK = zoneinfo.ZoneInfo('America/New_York')


def _at(hour, minute):
    """2024-11-03 hour:minute UTC, as a parser would hand it over: in New York time."""
    return datetime.datetime(2024, 11, 3, hour, minute, tzinfo=UTC).astimezone(NEW_YORK)


# In the order they happened. The clock reads 01:10, 01:50, 01:10, 01:30.
FIRST_0110_EDT = _at(5, 10)
LATER_0150_EDT = _at(5, 50)
SECOND_0110_EST = _at(6, 10)
LAST_0130_EST = _at(6, 30)
IN_ORDER = [FIRST_0110_EDT, LATER_0150_EDT, SECOND_0110_EST, LAST_0130_EST]


def _url_item(timestamp):
    url = f'https://example.test/{timestamp.astimezone(UTC):%H%M}z'
    return WebBrowser.URLItem('p', 1, url, 'title', timestamp, None, 1, 0, 0, 0, False, None)


def _instants(timestamps):
    return [t.astimezone(UTC) for t in timestamps]


class TestTheFixtureCrossesTheRepeatedHour(unittest.TestCase):

    def test_the_times_fall_on_both_sides_of_the_change(self):
        # Guards the fixture: if these stop being in the repeated hour, nothing below
        # tests anything.
        self.assertEqual([0, 0, 1, 1], [t.fold for t in IN_ORDER])
        self.assertEqual(['EDT', 'EDT', 'EST', 'EST'], [t.tzname() for t in IN_ORDER])
        self.assertEqual([1, 1, 1, 1], [t.hour for t in IN_ORDER])
        # Compared as they are, the later EST time sorts first: the bug being fixed.
        self.assertLess(SECOND_0110_EST, LATER_0150_EDT)


class TestSortingByInstant(unittest.TestCase):

    def shuffled_items(self):
        return [_url_item(t) for t in (LAST_0130_EST, SECOND_0110_EST, LATER_0150_EDT,
                                       FIRST_0110_EDT)]

    def test_timeline_sort_key_orders_by_instant(self):
        ordered = sorted(self.shuffled_items(), key=timeline_sort_key)
        self.assertEqual(_instants(IN_ORDER), _instants(i.timestamp for i in ordered))

    def test_the_comparison_operator_orders_by_instant(self):
        ordered = sorted(self.shuffled_items())
        self.assertEqual(_instants(IN_ORDER), _instants(i.timestamp for i in ordered))
        self.assertTrue(_url_item(LATER_0150_EDT) < _url_item(SECOND_0110_EST))
        self.assertFalse(_url_item(SECOND_0110_EST) < _url_item(LATER_0150_EDT))

    def test_records_keep_their_time_and_zone(self):
        # Only the ordering looks at UTC; what is shown stays in the chosen zone.
        items = self.shuffled_items()
        before = [(i.timestamp, i.timestamp.fold, i.timestamp.tzinfo) for i in items]
        sorted(items, key=timeline_sort_key)
        sorted(items)
        self.assertEqual(before, [(i.timestamp, i.timestamp.fold, i.timestamp.tzinfo)
                                  for i in items])

    def test_untimed_last_and_naive_as_utc_still_hold(self):
        untimed = _url_item(LAST_0130_EST)
        untimed.timestamp = None
        naive = _url_item(LAST_0130_EST)
        # 05:55 UTC, between 01:50 EDT (05:50) and 01:10 EST (06:10).
        naive.timestamp = datetime.datetime(2024, 11, 3, 5, 55)
        ordered = sorted([untimed, _url_item(SECOND_0110_EST), naive,
                          _url_item(LATER_0150_EDT)], key=timeline_sort_key)
        self.assertEqual(['https://example.test/0550z', naive.url,
                          'https://example.test/0610z', untimed.url],
                         [i.url for i in ordered])
        self.assertIs(naive, ordered[1])
        self.assertIs(untimed, ordered[3])


class TestTheEndsOfDatetimesRange(unittest.TestCase):
    """datetime.max stands in for a value too large to convert. In a zone behind UTC its
    instant is past the range, and converting it raises; the sort must not."""

    def test_extreme_times_sort_at_the_ends_instead_of_raising(self):
        far = _url_item(LATER_0150_EDT)
        far.timestamp = datetime.datetime.max.replace(tzinfo=NEW_YORK)
        early = _url_item(LATER_0150_EDT)
        early.timestamp = datetime.datetime.min.replace(tzinfo=zoneinfo.ZoneInfo('Asia/Tokyo'))
        middle = _url_item(LATER_0150_EDT)
        for ordered in (sorted([far, middle, early], key=timeline_sort_key),
                        sorted([far, middle, early])):
            self.assertEqual([early, middle, far], ordered)


class TestTheTimelineSheet(unittest.TestCase):

    def test_xlsx_timeline_rows_are_in_the_order_they_happened(self):
        session = AnalysisSession()
        session.timezone = NEW_YORK
        session.parsed_artifacts = [_url_item(t) for t in (LAST_0130_EST, SECOND_0110_EST,
                                                           LATER_0150_EDT, FIRST_0110_EDT)]
        buffer = io.BytesIO()
        session.generate_excel(buffer)
        buffer.seek(0)
        sheet = openpyxl.load_workbook(buffer)['Timeline']
        urls = [row[2] for row in sheet.iter_rows(min_row=3, values_only=True)
                if row[2] and row[2].startswith('https://example.test/')]
        self.assertEqual(['https://example.test/0510z', 'https://example.test/0550z',
                          'https://example.test/0610z', 'https://example.test/0630z'], urls)


class TestFirefoxClosedTabs(unittest.TestCase):
    """The Sessions sheet and JSONL list a window's closed tabs oldest close first."""

    @classmethod
    def setUpClass(cls):
        cls.profile = tempfile.mkdtemp()
        closed = [{'closedAt': int(t.timestamp() * 1000),
                   'state': {'entries': [{'url': _url_item(t).url, 'title': 'Closed'}]}}
                  for t in (SECOND_0110_EST, LATER_0150_EDT)]
        doc = {'selectedWindow': 1,
               'windows': [{'selected': 1,
                            'tabs': [{'index': 1, 'lastAccessed': 1730620000000,
                                      'entries': [{'url': 'https://open.test/'}]}],
                            '_closedTabs': closed}]}
        with open(os.path.join(cls.profile, 'sessionstore.jsonlz4'), 'wb') as f:
            f.write(_jsonlz4(doc))
        ff = Firefox(cls.profile, no_copy=True, temp_dir=None, timezone=NEW_YORK)
        ff.parsed_artifacts = []
        ff.get_sessionstore(cls.profile)
        session = AnalysisSession()
        session.timezone = NEW_YORK
        session.parsed_artifacts = list(ff.parsed_artifacts)
        session.session_structures = [{'profile': cls.profile, **ff.session_structure}]
        cls.session = session

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.profile, ignore_errors=True)

    def test_jsonl_closed_tabs_oldest_close_first(self):
        path = os.path.join(self.profile, 'report.jsonl')
        self.session.generate_jsonl(path)
        with open(path, encoding='utf-8') as f:
            windows = [r for r in map(json.loads, f)
                       if r['data_type'] == 'firefox:session:window']
        self.assertEqual(['https://example.test/0550z', 'https://example.test/0610z'],
                         [tab['url'] for tab in windows[0]['closed_tabs']])

    def test_sessions_sheet_closed_tabs_oldest_close_first(self):
        buffer = io.BytesIO()
        self.session.generate_excel(buffer)
        buffer.seek(0)
        sheet = openpyxl.load_workbook(buffer)['Sessions']
        closed = [url for row in sheet.iter_rows(values_only=True)
                  for url in ('https://example.test/0550z', 'https://example.test/0610z')
                  if any(c is not None and 'Closed ' in str(c) for c in row)
                  and any(c == url for c in row)]
        self.assertEqual(['https://example.test/0550z', 'https://example.test/0610z'], closed)


class TestWindowLastNavigation(unittest.TestCase):

    def test_a_window_is_dated_by_its_latest_navigation_instant(self):
        session = _session()
        session.timezone = NEW_YORK
        session.session_structures = [{
            'profile': 'p', 'browser': 'Chrome',
            'windows': {1: {'type': 'Normal'}},
            'tabs': {10: {'window_id': 1, 'index': 0, 'selected_nav_index': 1}},
            'active_window': 1,
            'tab_current_urls': {10: ('https://b.test/', 'B')},
            'tab_nav_stacks': {10: {0: ('https://b.test/', 'B', SECOND_0110_EST),
                                    1: ('https://a.test/', 'A', LATER_0150_EDT)}},
        }]
        window = next(r for r in session.session_window_records()
                      if r['window_id'] == 1)
        self.assertEqual(SECOND_0110_EST.astimezone(UTC),
                         datetime.datetime.fromisoformat(window['datetime']).astimezone(UTC))


class TestCacheStorageEntries(unittest.TestCase):
    """The Service Workers sheet lists a cache's entries newest first."""

    def test_cache_entries_newest_first(self):
        def entry(timestamp):
            return WebBrowser.ServiceWorkerCacheStorageItem(
                'p', 'https://sw.test/', None, 'v1', None, _url_item(timestamp).url, 'GET',
                200, 'OK', None, None, None, None, None, timestamp, None, None, None)

        session = _session()
        session.timezone = NEW_YORK
        session.parsed_storage = [entry(LATER_0150_EDT), entry(SECOND_0110_EST)]
        buffer = io.BytesIO()
        session.generate_excel(buffer)
        buffer.seek(0)
        sheet = openpyxl.load_workbook(buffer)['Service Workers']
        urls = [c for row in sheet.iter_rows(values_only=True) for c in row
                if c in ('https://example.test/0550z', 'https://example.test/0610z')]
        self.assertEqual(['https://example.test/0610z', 'https://example.test/0550z'], urls)


if __name__ == '__main__':
    unittest.main()
