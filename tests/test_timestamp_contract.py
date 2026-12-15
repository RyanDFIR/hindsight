"""What to_datetime returns for a value it can't convert, and how its callers use that.

The answer used to depend on things that should not matter. One too-large value came back
as year 9999, as 1970 or as None depending on `quiet`, on the report's timezone and on
the operating system, so fixing it for one combination left another wrong.
"""
import datetime
import io
import itertools
import json
import os
import sqlite3
import tempfile
import types
import unittest
import zoneinfo

from pyhindsight.analysis import AnalysisSession
from pyhindsight.browsers.chrome import Chrome
from pyhindsight.browsers.firefox import Firefox
from pyhindsight.browsers.webbrowser import timeline_sort_key, utc_instant
from pyhindsight.plugins import generic_timestamps
from pyhindsight.utils import MAX_CONVERTIBLE_WEBKIT_MICROSECONDS, friendly_date, to_datetime

UTC = datetime.timezone.utc
EPOCH = datetime.datetime(1970, 1, 1, tzinfo=UTC)
ZONES = {
    'no timezone': None,
    'UTC': UTC,
    'behind UTC': zoneinfo.ZoneInfo('America/New_York'),
    'ahead of UTC': zoneinfo.ZoneInfo('Asia/Kolkata'),
    'ahead of UTC, fixed offset': datetime.timezone(datetime.timedelta(hours=14)),
}
TOO_LARGE = (MAX_CONVERTIBLE_WEBKIT_MICROSECONDS, 2 ** 63 - 1, str(2 ** 63 - 1), '9' * 40,
             float('inf'))
NOT_TIMES = ('garbage', '', None, float('nan'), float('-inf'), [1], 2600000000000)


class TestContract(unittest.TestCase):

    def test_too_large_is_year_9999_in_every_zone(self):
        for value, (name, zone) in itertools.product(TOO_LARGE, ZONES.items()):
            with self.subTest(value=value, zone=name):
                with self.assertLogs('pyhindsight.utils', 'WARNING') as logs:
                    result = to_datetime(value, zone)
                self.assertEqual(9999, result.year)
                self.assertIsNotNone(result.tzinfo)
                self.assertIn(str(value), logs.output[0])

    def test_unreadable_is_the_epoch_in_every_zone(self):
        for value, (name, zone) in itertools.product(NOT_TIMES, ZONES.items()):
            with self.subTest(value=value, zone=name):
                with self.assertLogs('pyhindsight.utils', 'WARNING'):
                    self.assertEqual(EPOCH, to_datetime(value, zone))

    def test_none_on_failure_covers_both_stand_ins(self):
        for value, (name, zone) in itertools.product(TOO_LARGE + NOT_TIMES, ZONES.items()):
            with self.subTest(value=value, zone=name):
                with self.assertLogs('pyhindsight.utils', 'WARNING'):
                    self.assertIsNone(to_datetime(value, zone, none_on_failure=True))

    def test_quiet_changes_the_log_and_nothing_else(self):
        ordinary = (0, -1, 13363303391354559, 1655000000123, 253402257600)
        for value, (name, zone) in itertools.product(TOO_LARGE + NOT_TIMES + ordinary, ZONES.items()):
            with self.subTest(value=value, zone=name):
                for none_on_failure in (False, True):
                    loud = to_datetime(value, zone, none_on_failure=none_on_failure)
                    with self.assertNoLogs('pyhindsight.utils', 'WARNING'):
                        quiet = to_datetime(value, zone, quiet=True, none_on_failure=none_on_failure)
                    self.assertEqual(loud, quiet)
                    self.assertIs(type(loud), type(quiet))

    def test_warning_stays_on_one_line(self):
        # The value comes from the profile, so a line break in it must not start a new log entry.
        for value in ('garbage\n2026-01-01 forged entry', '9' * 40 + '\n'):
            with self.subTest(value=value):
                with self.assertLogs('pyhindsight.utils', 'WARNING') as logs:
                    to_datetime(value, UTC)
                self.assertNotIn('\n', logs.output[0])

    def test_time_that_fits_in_utc_but_not_in_the_zone(self):
        # One second before the end of year 9999. It converts, until it is moved ahead.
        value = MAX_CONVERTIBLE_WEBKIT_MICROSECONDS - 1_000_000
        kolkata = ZONES['ahead of UTC']
        self.assertEqual(datetime.datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC),
                         to_datetime(value, ZONES['behind UTC'], none_on_failure=True))
        self.assertEqual(9999, to_datetime(value, kolkata, quiet=True).year)
        # The stand-in is a different instant from the stored one, so it is not given to
        # a caller that asked for no stand-ins.
        self.assertIsNone(to_datetime(value, kolkata, quiet=True, none_on_failure=True))

    def test_time_below_year_1_in_the_zone_is_not_the_far_future(self):
        for value in (-62135590000, datetime.datetime(1, 1, 1, 1, tzinfo=UTC)):
            with self.subTest(value=value):
                zone = ZONES['behind UTC']
                self.assertEqual(EPOCH, to_datetime(value, zone, quiet=True))
                self.assertIsNone(to_datetime(value, zone, quiet=True, none_on_failure=True))

    def test_datetime_input_follows_the_same_rules(self):
        latest = datetime.datetime.max.replace(tzinfo=UTC)
        kolkata = ZONES['ahead of UTC']
        self.assertEqual(9999, to_datetime(latest, kolkata, quiet=True).year)
        self.assertIsNone(to_datetime(latest, kolkata, quiet=True, none_on_failure=True))

    def test_datetime_without_a_timezone_is_utc(self):
        # It was taken as the analysis machine's local time, so the result depended on
        # where Hindsight ran. The expected hours hold whatever zone this test runs in.
        naive = datetime.datetime(2023, 7, 1, 12)
        noon = naive.replace(tzinfo=UTC)
        for name, zone in ZONES.items():
            with self.subTest(zone=name):
                result = to_datetime(naive, zone)
                self.assertIsNotNone(result.tzinfo)
                self.assertEqual(noon, result)
        self.assertEqual('2023-07-01 08:00:00', friendly_date(to_datetime(naive, ZONES['behind UTC'])))

    def test_unix_seconds_past_year_3000_convert_on_every_os(self):
        # fromtimestamp() raises OSError for this on Windows, which made it 1970 there.
        self.assertEqual(datetime.datetime(9999, 12, 31, 12, tzinfo=UTC),
                         to_datetime(253402257600, UTC))

    def test_largest_value_that_fits_is_not_replaced(self):
        # As a float this rounds up to the limit.
        self.assertEqual(datetime.datetime.max.replace(tzinfo=UTC),
                         to_datetime(MAX_CONVERTIBLE_WEBKIT_MICROSECONDS - 1, none_on_failure=True))

    def test_stand_ins_can_be_sorted_and_written(self):
        ordinary = to_datetime(13363303391354559, UTC)
        for value, (name, zone) in itertools.product(TOO_LARGE, ZONES.items()):
            with self.subTest(value=value, zone=name):
                result = to_datetime(value, zone, quiet=True)
                self.assertGreater(utc_instant(result), ordinary)
                self.assertEqual([ordinary, result], [
                    i.timestamp for i in sorted(
                        (types.SimpleNamespace(timestamp=t) for t in (result, ordinary)),
                        key=timeline_sort_key)])
                self.assertTrue(friendly_date(result).startswith('9999-12-31 '))
                self.assertTrue(result.isoformat().startswith('9999-12-31T'))


class TestKnownUnit(unittest.TestCase):
    """A caller that knows the unit says so, and the number's size stops mattering."""

    def test_dates_the_guess_cannot_place(self):
        for year in (1601, 1969, 1970, 2000, 2009, 2024, 2060, 9999):
            expected = datetime.datetime(year, 7, 1, 12, 30, 15, tzinfo=UTC)
            unix = (expected - EPOCH) // datetime.timedelta(seconds=1)
            for unit, value in (('unix_s', unix), ('unix_ms', unix * 1000),
                                ('unix_us', unix * 1_000_000),
                                ('webkit_us', (unix + 11644473600) * 1_000_000)):
                for stored in (value, str(value)):
                    with self.subTest(year=year, unit=unit, type=type(stored)):
                        self.assertEqual(expected, to_datetime(
                            stored, UTC, unit=unit, none_on_failure=True))

    def test_agrees_with_the_guess_where_the_guess_works(self):
        for unit, value in (('webkit_us', 13363303391354559), ('unix_us', 1655000000123457),
                            ('unix_ms', 1655000000123), ('unix_s', 1655000000)):
            with self.subTest(unit=unit):
                guessed, told = to_datetime(value, UTC), to_datetime(value, UTC, unit=unit)
                self.assertEqual(guessed, told)
                self.assertIs(type(guessed), type(told))  # same precision in the output

    def test_failures_follow_the_same_rules(self):
        for unit in ('webkit_us', 'unix_us', 'unix_ms', 'unix_s'):
            for zone_name, zone in ZONES.items():
                with self.subTest(unit=unit, zone=zone_name):
                    self.assertEqual(9999, to_datetime(10 ** 30, zone, quiet=True, unit=unit).year)
                    for bad in (-10 ** 30, 'garbage'):
                        self.assertEqual(EPOCH, to_datetime(bad, zone, quiet=True, unit=unit))
                    self.assertIsNone(to_datetime(None, zone, unit=unit))
                    self.assertIsNotNone(to_datetime(0, zone, unit=unit))
                    for bad in (10 ** 30, -10 ** 30, 'garbage', None):
                        self.assertIsNone(to_datetime(
                            bad, zone, quiet=True, none_on_failure=True, unit=unit))

    def test_a_misspelled_unit_raises(self):
        with self.assertRaises(ValueError):
            to_datetime(1655000000, UTC, unit='seconds')


class TestCallers(unittest.TestCase):

    def test_firefox_null_times_stay_empty(self):
        con = sqlite3.connect(os.path.join(self.tmp, 'places.sqlite'))
        con.execute('CREATE TABLE moz_places (id, url, title, visit_count, typed, hidden, '
                    'last_visit_date, frecency)')
        con.execute('CREATE TABLE moz_historyvisits (id, from_visit, place_id, visit_date, '
                    'visit_type, session)')
        con.execute('CREATE TABLE moz_bookmarks (id, type, fk, parent, title, dateAdded, '
                    'lastModified, guid)')
        con.execute("INSERT INTO moz_places VALUES (1, 'https://a.example/', 'A', 1, 0, 0, NULL, 1)")
        con.execute('INSERT INTO moz_historyvisits VALUES (1, 0, 1, NULL, 1, 0)')
        con.execute("INSERT INTO moz_bookmarks VALUES (3, 1, 1, 2, 'A', NULL, NULL, 'b')")
        con.commit()
        con.close()
        con = sqlite3.connect(os.path.join(self.tmp, 'cookies.sqlite'))
        con.execute('CREATE TABLE moz_cookies (name, value, host, path, expiry, lastAccessed, '
                    'creationTime, isSecure, isHttpOnly, sameSite)')
        con.execute("INSERT INTO moz_cookies VALUES ('n', 'v', '.a.example', '/', 0, NULL, NULL, 0, 0, 0)")
        con.commit()
        con.close()
        firefox = Firefox(self.tmp, no_copy=True, temp_dir=None, timezone=UTC)
        firefox.get_history(self.tmp, 'places.sqlite')
        firefox.get_bookmarks(self.tmp, 'places.sqlite')
        firefox.get_cookies(self.tmp, 'cookies.sqlite')
        self.assertEqual([None] * 3, [i.timestamp for i in firefox.parsed_artifacts])

        # Every output still writes the untimed rows.
        session = AnalysisSession()
        session.timezone = UTC
        session.parsed_artifacts = firefox.parsed_artifacts
        session.generate_excel(io.BytesIO())
        session.generate_sqlite(os.path.join(self.tmp, 'out.sqlite'))
        session.generate_jsonl(os.path.join(self.tmp, 'out.jsonl'))
        con = sqlite3.connect(os.path.join(self.tmp, 'out.sqlite'))
        self.assertEqual([(None,)] * 3, con.execute('SELECT timestamp FROM timeline').fetchall())
        con.close()

    def test_firefox_dates_before_mid_2010(self):
        # A 2009 visit, bookmark and cookie, and a built-in add-on's 2000-01-01 install
        # date, all came out as 1970.
        when = datetime.datetime(2009, 3, 4, 5, 6, 7, 89, tzinfo=UTC)
        us = (when - EPOCH) // datetime.timedelta(microseconds=1)
        con = sqlite3.connect(os.path.join(self.tmp, 'cookies.sqlite'))
        con.execute('CREATE TABLE moz_cookies (name, value, host, path, expiry, lastAccessed, '
                    'creationTime, isSecure, isHttpOnly, sameSite)')
        con.execute('INSERT INTO moz_cookies VALUES (?,?,?,?,?,?,?,?,?,?)',
                    ('n', 'v', '.a.example', '/', 0, us + 1, us, 0, 0, 0))
        con.commit()
        con.close()
        self.write('extensions.json', {'addons': [{
            'id': 'x@example', 'type': 'extension', 'version': '1', 'location': 'app-builtin',
            'defaultLocale': {'name': 'X'}, 'installDate': 946684800000,
            'updateDate': 946684800000}]})
        con = sqlite3.connect(os.path.join(self.tmp, 'places.sqlite'))
        con.execute('CREATE TABLE moz_places (id, url, title, visit_count, typed, hidden, '
                    'last_visit_date, frecency)')
        con.execute('CREATE TABLE moz_historyvisits (id, from_visit, place_id, visit_date, '
                    'visit_type, session)')
        con.execute('CREATE TABLE moz_bookmarks (id, type, fk, parent, title, dateAdded, '
                    'lastModified, guid)')
        con.execute('INSERT INTO moz_places VALUES (?,?,?,?,?,?,?,?)',
                    (1, 'https://a.example/', 'A', 1, 0, 0, us + 1, 100))
        con.execute('INSERT INTO moz_historyvisits VALUES (?,?,?,?,?,?)', (1, 0, 1, us, 1, 0))
        con.executemany('INSERT INTO moz_bookmarks VALUES (?,?,?,?,?,?,?,?)', [
            (2, 2, None, 1, 'Folder', us, us + 1, 'folder'),
            (3, 1, 1, 2, 'A', us, us + 1, 'bookmark')])
        con.commit()
        con.close()
        later = when + datetime.timedelta(microseconds=1)
        firefox = Firefox(self.tmp, no_copy=True, temp_dir=None, timezone=UTC)

        firefox.get_history(self.tmp, 'places.sqlite')
        visit, = firefox.parsed_artifacts
        self.assertEqual((when, later), (visit.timestamp, visit.last_visit_time))

        firefox.parsed_artifacts.clear()
        firefox.get_bookmarks(self.tmp, 'places.sqlite')
        folder, bookmark = firefox.parsed_artifacts
        self.assertEqual((when, later), (folder.timestamp, folder.date_modified))
        self.assertEqual(when, bookmark.timestamp)

        firefox.parsed_artifacts.clear()
        firefox.get_cookies(self.tmp, 'cookies.sqlite')
        self.assertEqual([when, later],
                         [i.timestamp for i in firefox.parsed_artifacts
                          if i.row_type.startswith('cookie')])
        firefox.get_extensions(self.tmp, 'extensions.json')
        extension = firefox.installed_extensions['data'][0]
        self.assertEqual('2000-01-01 00:00:00.000', friendly_date(extension.install_time))

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name

    def chrome(self, zone):
        return Chrome(self.tmp, version=[130], no_copy=True, timezone=zone)

    def write(self, name, data):
        with open(os.path.join(self.tmp, name), 'w', encoding='utf-8') as f:
            json.dump(data, f)

    def test_preferences_probe_skips_numbers_that_are_not_times(self):
        self.write('Preferences', {
            'a_hash': 2 ** 63 - 1, 'some_group': {'another_hash': '9' * 30, 'name': 'text'},
            'a_real_time': '13363303391354559'})
        for name, zone in ZONES.items():
            with self.subTest(zone=name):
                chrome = self.chrome(zone)
                chrome.get_preferences(self.tmp, 'Preferences')
                self.assertEqual(['a_real_time [in Preferences]'],
                                 [i.key for i in chrome.parsed_artifacts])

    def test_extension_times_that_cannot_be_read_are_left_off(self):
        self.write('Secure Preferences', {'extensions': {'settings': {'a' * 32: {
            'first_install_time': str(2 ** 63 - 1), 'last_update_time': '13363303391354559',
            'manifest': {'name': 'Example', 'version': '1'}}}}})
        chrome = self.chrome(UTC)
        with self.assertLogs('pyhindsight.utils', 'WARNING') as logs:
            chrome.get_extension_settings(self.tmp, 'Secure Preferences')
        extension = chrome._extensions_by_id['a' * 32]
        self.assertIsNone(extension.install_time)
        self.assertEqual(2024, extension.update_time.year)
        # The stored value is still findable.
        self.assertIn(str(2 ** 63 - 1), logs.output[0])

    def test_tab_last_active_time_too_large_keeps_the_raw_value(self):
        timestamp, note = Chrome.interpret_last_active_time(2 ** 63 - 1, UTC)
        self.assertIsNone(timestamp)
        self.assertEqual(f'unparsed timestamp value: {2 ** 63 - 1}', note)

    def test_generic_timestamp_plugin_does_not_name_a_failed_guess(self):
        def item(value):
            return types.SimpleNamespace(row_type='cookie (created)', value=value,
                                         interpretation=None)
        real, labelled, junk = item('1655000000123'), item('timestamp=1655000000'), \
            item('timestamp=20200526131413')
        session = types.SimpleNamespace(parsed_artifacts=[real, labelled, junk], parsed_storage=[])
        with self.assertNoLogs('pyhindsight.utils', 'WARNING'):
            self.assertEqual('2 timestamps parsed', generic_timestamps.plugin(session))
        self.assertEqual('2022-06-12 02:13:20.123 [potential timestamp]', real.interpretation)
        self.assertEqual('2022-06-12 02:13:20 [potential timestamp]', labelled.interpretation)
        self.assertIsNone(junk.interpretation)


if __name__ == '__main__':
    unittest.main()
