import datetime
import json
import os
import pathlib
import shutil
import sqlite3
import tempfile
import types
import unittest
import zoneinfo

import openpyxl

from pyhindsight.analysis import AnalysisSession
from pyhindsight.artifact_filter import ArtifactFilter
from pyhindsight.browsers.safari import MAC_EPOCH, SAFARI_VISIT_ORIGINS, Safari, mac_absolute_to_datetime
from pyhindsight.browsers.webbrowser import ARTIFACT_STATUS_FAILED
from pyhindsight.plugins import (
    chrome_extensions, google_searches, query_string_parser, time_discrepancy_finder)

UTC = datetime.timezone.utc

# 2024-01-15 10:00:00.250000 UTC, in seconds since 2001-01-01.
T0 = 727005600.25

ITEMS = '''CREATE TABLE history_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT, domain_expansion TEXT,
    visit_count INTEGER NOT NULL{extra})'''
VISITS = '''CREATE TABLE history_visits (
    id INTEGER PRIMARY KEY AUTOINCREMENT, history_item INTEGER NOT NULL, visit_time REAL,
    title TEXT, load_successful BOOLEAN NOT NULL DEFAULT 1,
    http_non_get BOOLEAN NOT NULL DEFAULT 0, synthesized BOOLEAN NOT NULL DEFAULT 0,
    redirect_source INTEGER, redirect_destination INTEGER, origin INTEGER NOT NULL DEFAULT 0,
    generation INTEGER NOT NULL DEFAULT 0, attributes INTEGER NOT NULL DEFAULT 0,
    score INTEGER NOT NULL DEFAULT 0)'''
TOMBSTONES = '''CREATE TABLE history_tombstones (
    id INTEGER PRIMARY KEY AUTOINCREMENT, start_time REAL NOT NULL, end_time REAL NOT NULL,
    url TEXT, generation INTEGER NOT NULL DEFAULT 0)'''


class SafariTestCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def make_db(self, *parts, items=(), visits=(), tombstones=(), ios=False, user_version=15):
        """A Safari folder. `visits` are dicts of history_visits columns."""
        folder = os.path.join(self.root, *parts)
        os.makedirs(folder, exist_ok=True)
        conn = sqlite3.connect(os.path.join(folder, 'History.db'))
        conn.execute(ITEMS.format(extra=', status_code INTEGER NOT NULL DEFAULT 0' if ios else ''))
        conn.execute(VISITS)
        conn.execute(TOMBSTONES)
        conn.execute(f'PRAGMA user_version = {user_version}')
        conn.executemany('INSERT INTO history_items (id, url, visit_count) VALUES (?, ?, ?)', items)
        for visit in visits:
            conn.execute(f'INSERT INTO history_visits ({", ".join(visit)}) '
                         f'VALUES ({", ".join("?" * len(visit))})', tuple(visit.values()))
        conn.executemany(
            'INSERT INTO history_tombstones (start_time, end_time, url) VALUES (?, ?, ?)', tombstones)
        conn.commit()
        conn.close()
        return folder

    def parse(self, folder, timezone=UTC):
        browser = Safari(folder, timezone=timezone)
        browser.progress_mode = 'none'
        browser.process()
        return browser

    def one(self, item=(1, 'https://example.com/', 1), **visit):
        folder = self.make_db('Safari', items=[item], visits=[
            {'history_item': 1, 'visit_time': T0, 'title': 'Example', **visit}])
        (record,) = self.parse(folder).parsed_artifacts
        return record


class TestMacAbsoluteTime(unittest.TestCase):
    def test_seconds_are_counted_from_2001(self):
        self.assertEqual(datetime.datetime(2024, 1, 15, 10, 0, 0, 250000, tzinfo=UTC),
                         mac_absolute_to_datetime(T0))
        self.assertEqual(datetime.datetime(2001, 1, 1, tzinfo=UTC), mac_absolute_to_datetime(0))

    def test_the_timezone_is_applied(self):
        result = mac_absolute_to_datetime(T0, zoneinfo.ZoneInfo('Asia/Tokyo'))
        self.assertEqual('2024-01-15T19:00:00.250+09:00', result.isoformat())

    def test_no_fraction_is_added_or_dropped(self):
        for value, expected in ((727005600.0, '10:00:00+00:00'), (727005600.971176, '10:00:00.971176+00:00')):
            with self.subTest(value=value):
                self.assertEqual(f'2024-01-15T{expected}', mac_absolute_to_datetime(value).isoformat())

    def test_a_value_that_is_not_a_time_is_none(self):
        for value in (None, 'soon', b'\x00', float('nan'), float('inf'), 1e30, -1e30):
            with self.subTest(value=value):
                self.assertIsNone(mac_absolute_to_datetime(value, UTC))


class TestVisits(SafariTestCase):
    def test_one_record_per_visit(self):
        folder = self.make_db(
            'Safari', items=[(1, 'https://example.com/', 2), (2, 'https://example.org/', 1)],
            visits=[{'history_item': 1, 'visit_time': T0, 'title': 'First'},
                    {'history_item': 2, 'visit_time': T0 + 10, 'title': 'Other'},
                    {'history_item': 1, 'visit_time': T0 + 60, 'title': 'Second'}])
        browser = self.parse(folder)
        records = browser.parsed_artifacts
        self.assertEqual(['First', 'Other', 'Second'], [r.title for r in records])
        self.assertEqual([2, 1, 2], [r.visit_count for r in records])
        self.assertEqual(records[2].visit_time, records[0].last_visit_time)
        self.assertEqual('History.db', records[0].source_item)
        result = browser.artifact_results['History.db']
        self.assertEqual((3, False), (result.count, result.is_partial))

    def test_the_schema_version_is_reported(self):
        browser = self.parse(self.make_db('Safari', user_version=16, ios=True))
        self.assertEqual([16], browser.version)
        self.assertEqual('History.db schema v16', browser.display_version)

    def test_the_ios_table_with_status_code_is_read(self):
        folder = self.make_db('Safari', ios=True, items=[(1, 'https://example.com/', 1)],
                              visits=[{'history_item': 1, 'visit_time': T0}])
        self.assertEqual(1, len(self.parse(folder).parsed_artifacts))

    def test_redirects_name_both_ends(self):
        folder = self.make_db(
            'Safari', items=[(1, 'http://example.com/', 1), (2, 'https://example.com/', 1)],
            visits=[{'id': 5, 'history_item': 1, 'visit_time': T0, 'redirect_destination': 6},
                    {'id': 6, 'history_item': 2, 'visit_time': T0 + 1, 'redirect_source': 5}])
        first, second = self.parse(folder).parsed_artifacts
        self.assertEqual('Redirected to: https://example.com/', first.value)
        self.assertIsNone(first.from_visit)
        self.assertEqual('Redirected from: http://example.com/', second.value)
        self.assertEqual(5, second.from_visit)

    def test_a_redirect_to_a_missing_visit_gives_its_number(self):
        self.assertEqual('Redirected to: visit 99',
                         self.one(redirect_destination=99).value)

    def test_origin_is_shown_with_its_reported_meaning(self):
        for origin, expected in (
                (0, 'Origin 0 (reportedly this device)'),
                (1, 'Origin 1 (reportedly synced from another device)'),
                (7, 'Origin 7 (unknown)')):
            with self.subTest(origin=origin):
                shutil.rmtree(os.path.join(self.root, 'Safari'), ignore_errors=True)
                self.assertEqual(expected, self.one(origin=origin).visit_source)

    def test_flags_are_described(self):
        self.assertEqual(
            'Page did not load successfully; Request was not a GET; '
            'Marked as synthesized by Safari',
            self.one(load_successful=0, http_non_get=1, synthesized=1).value)

    def test_an_ordinary_visit_has_no_note(self):
        self.assertIsNone(self.one().value)


class TestDamagedAndUnparsedData(SafariTestCase):
    """Nothing Hindsight cannot read or does not parse goes unmentioned."""

    def test_a_visit_without_its_page_is_kept(self):
        folder = self.make_db('Safari', visits=[
            {'history_item': 4, 'visit_time': T0, 'title': 'Orphan'}])
        (record,) = self.parse(folder).parsed_artifacts
        self.assertIsNone(record.url)
        self.assertEqual('Orphan', record.title)
        self.assertEqual('URL unknown: history_items record 4 is missing or could not be read', record.value)

    def test_the_last_visit_is_the_latest_when_clocks_go_back(self):
        # 2024-11-03 05:50 and 06:10 UTC are 01:50 EDT and 01:10 EST in New York.
        first = (datetime.datetime(2024, 11, 3, 5, 50, tzinfo=UTC) - MAC_EPOCH).total_seconds()
        folder = self.make_db('Safari', items=[(1, 'https://example.com/', 2)], visits=[
            {'history_item': 1, 'visit_time': first}, {'history_item': 1, 'visit_time': first + 1200}])
        records = self.parse(folder, timezone=zoneinfo.ZoneInfo('America/New_York')).parsed_artifacts
        for record in records:
            # In UTC: Python never counts a time in the repeated hour equal to one in another zone.
            self.assertEqual(datetime.datetime(2024, 11, 3, 6, 10, tzinfo=UTC),
                             record.last_visit_time.astimezone(UTC))

    def test_a_time_finer_than_a_microsecond_keeps_its_stored_value(self):
        for value, rounded in ((727005600.0000001, True), (727005600.0000002, True),
                               (727005600.971176, False), (727005600, False)):
            with self.subTest(value=value):
                shutil.rmtree(os.path.join(self.root, 'Safari'), ignore_errors=True)
                self.assertEqual(
                    f'Visit time rounded to the microsecond (stored value: {value!r})' if rounded else None,
                    self.one(visit_time=value).value)

    def test_a_page_without_a_url_is_explained(self):
        for stored in (None, ''):
            with self.subTest(stored=stored):
                shutil.rmtree(os.path.join(self.root, 'Safari'), ignore_errors=True)
                record = self.one(item=(1, stored, 1))
                self.assertEqual(stored, record.url)
                self.assertEqual('URL unknown: history_items record 1 has no URL', record.value)

    def test_a_visit_with_an_unreadable_time_is_kept(self):
        record = self.one(visit_time='soon')
        self.assertIsNone(record.timestamp)
        self.assertEqual("Visit time could not be read (stored value: 'soon')",
                         record.value)

    def test_text_that_is_not_utf8_is_escaped(self):
        folder = self.make_db('Safari', items=[(1, 'https://example.com/', 1)])
        conn = sqlite3.connect(os.path.join(folder, 'History.db'))
        conn.execute("INSERT INTO history_visits (history_item, visit_time, title) "
                     "VALUES (1, ?, CAST(X'61FF62' AS TEXT))", (T0,))
        conn.commit()
        conn.close()
        (record,) = self.parse(folder).parsed_artifacts
        self.assertEqual('a\\xffb', record.title)

    def test_pages_without_visits_are_counted_as_unparsed(self):
        folder = self.make_db(
            'Safari', items=[(1, 'https://example.com/', 1), (2, 'https://example.org/', 3)],
            visits=[{'history_item': 1, 'visit_time': T0}],
            tombstones=[(T0, T0 + 1, 'https://example.net/'), (T0, T0 + 5, None)])
        browser = self.parse(folder)
        result = browser.artifact_results['History.db']
        self.assertEqual((1, 1), (result.count, result.unparsed_records))
        self.assertEqual(2, browser.artifact_results['History.db tombstones'].count)

    def test_another_programs_history_db_is_reported_as_failed(self):
        folder = os.path.join(self.root, 'Other')
        os.makedirs(folder)
        conn = sqlite3.connect(os.path.join(folder, 'History.db'))
        conn.execute('CREATE TABLE something (id INTEGER)')
        conn.close()
        result = self.parse(folder).artifact_results['History.db']
        self.assertEqual(ARTIFACT_STATUS_FAILED, result.status)
        self.assertIn('no history_visits table', result.detail)

    def test_a_folder_without_history_db_is_reported_as_failed(self):
        # As when Safari is chosen (-b Safari) for a folder that holds another browser.
        folder = pathlib.Path(self.root, 'Default')
        folder.mkdir()
        (folder / 'History').write_bytes(b'')
        with self.assertLogs('pyhindsight.browsers.webbrowser', 'WARNING') as logs:
            browser = self.parse(str(folder))
        result = browser.artifact_results['History.db']
        self.assertNotIn('History.db tombstones', browser.artifact_results)  # one failure, not two
        self.assertEqual(ARTIFACT_STATUS_FAILED, result.status)
        self.assertIn('may not be a Safari profile', result.detail)
        self.assertIn('may not be a Safari profile', '\n'.join(logs.output))

    def test_a_file_that_is_not_a_database_is_reported_as_failed(self):
        folder = pathlib.Path(self.root, 'Safari')
        folder.mkdir()
        (folder / 'History.db').write_bytes(b'not a database' * 100)
        self.assertEqual(ARTIFACT_STATUS_FAILED, self.parse(str(folder)).artifact_results['History.db'].status)

    def test_damage_partway_keeps_what_was_read(self):
        folder = self.make_db(
            'Safari', items=[(n, f'https://example.com/{n}', 1) for n in range(1, 2001)],
            visits=[{'history_item': n, 'visit_time': T0 + n, 'title': 'x' * 200}
                    for n in range(1, 2001)])
        path = pathlib.Path(folder, 'History.db')
        conn = sqlite3.connect(path)
        page_size = conn.execute('PRAGMA page_size').fetchone()[0]
        conn.close()
        data = bytearray(path.read_bytes())
        # The last pages hold the newest visits.
        data[-20 * page_size:] = b'\xff' * (20 * page_size)
        path.write_bytes(data)
        browser = self.parse(folder)
        result = browser.artifact_results['History.db']
        self.assertEqual(1, result.unparsed_sources)
        # Pages whose visits were in the damaged part are not said to have none.
        self.assertEqual(0, result.unparsed_records)
        self.assertTrue(0 < len(browser.parsed_artifacts) < 2000)

    def test_visits_still_in_the_wal_are_read_and_the_source_is_unchanged(self):
        folder = self.make_db('Safari', items=[(1, 'https://example.com/', 1)])
        conn = sqlite3.connect(os.path.join(folder, 'History.db'))
        self.addCleanup(conn.close)
        conn.execute('PRAGMA journal_mode = WAL')
        conn.execute('INSERT INTO history_visits (history_item, visit_time) VALUES (1, ?)', (T0,))
        conn.commit()
        # A copy of the three files, as an examiner would have them.
        evidence = shutil.copytree(folder, os.path.join(self.root, 'evidence'))
        before = {p.name: p.read_bytes() for p in pathlib.Path(evidence).iterdir()}
        self.assertIn('History.db-wal', before)
        self.assertEqual(1, len(self.parse(evidence).parsed_artifacts))
        self.assertEqual(before, {p.name: p.read_bytes() for p in pathlib.Path(evidence).iterdir()})


class TestDiscovery(SafariTestCase):
    def find(self, *parts):
        session = AnalysisSession()
        found = session.find_browser_profiles(os.path.join(self.root, *parts))
        return {os.path.relpath(p, self.root).replace(os.sep, '/'):
                session.detected_profile_families.get(p) for p in found}

    def test_macos_and_ios_folders_are_found(self):
        self.make_db('Users', 'sam', 'Library', 'Safari')
        self.make_db('private', 'var', 'mobile', 'Library', 'Safari', ios=True)
        self.assertEqual({'Users/sam/Library/Safari': 'Safari',
                          'private/var/mobile/Library/Safari': 'Safari'}, self.find())

    def test_profiles_inside_the_safari_folder_are_found_when_it_is_the_input(self):
        self.make_db('Safari')
        self.make_db('Safari', 'Profiles', 'ABC')
        self.assertEqual({'Safari': 'Safari', 'Safari/Profiles/ABC': 'Safari'}, self.find('Safari'))

    def test_the_browser_type_can_be_forced(self):
        session = AnalysisSession(input_path=self.make_db('Safari'), browser_type='safari',
                                  temp_dir=self.root)
        session.progress_mode = 'none'
        self.assertTrue(session.run())
        self.assertEqual('Safari', session.browser_type)


class TestPlugins(SafariTestCase):
    """The parser leaves interpretation to the plugins, and its own rows don't stop them."""

    def run_plugin(self, plugin, *records):
        return plugin.plugin(types.SimpleNamespace(
            parsed_artifacts=list(records), parsed_storage=[], installed_extensions={'data': []}))

    def test_a_visit_with_a_note_is_still_interpreted(self):
        record = self.one(item=(1, 'https://example.com/?q=invented', 1), load_successful=0)
        self.assertIsNone(record.interpretation)
        self.run_plugin(query_string_parser, record)
        self.assertEqual('q: invented  [Query String Parser]', record.interpretation)
        self.assertEqual('Page did not load successfully', record.value)

    def test_a_visit_without_a_url_does_not_stop_a_plugin(self):
        record = self.one(item=(1, None, 1))
        for plugin in (chrome_extensions, google_searches, query_string_parser, time_discrepancy_finder):
            with self.subTest(plugin=plugin.__name__):
                self.run_plugin(plugin, record)
                self.assertIsNone(record.interpretation)


class TestDeletedHistory(SafariTestCase):
    """Each history_tombstones row is a record of its own, with every field as stored."""

    def deletions(self, tombstones, **kwargs):
        folder = self.make_db('Safari', items=[(1, 'https://example.com/', 1)],
                              visits=[{'history_item': 1, 'visit_time': T0}], tombstones=tombstones)
        browser = self.parse(folder, **kwargs)
        return [r for r in browser.parsed_artifacts if r.row_type == 'history deletion'], browser

    def test_a_cleared_period(self):
        (record,), browser = self.deletions([(T0, T0 + 3600, None)])
        self.assertEqual(datetime.datetime(2024, 1, 15, 11, 0, 0, 250000, tzinfo=UTC), record.timestamp)
        self.assertIsNone(record.url)
        self.assertEqual('start_time 2024-01-15T10:00:00.250+00:00 (stored value: 727005600.25); '
                         'end_time 2024-01-15T11:00:00.250+00:00 (stored value: 727009200.25); '
                         'generation 0; id 1', record.value)
        self.assertIsNone(record.interpretation)
        self.assertEqual('History.db', record.source_item)
        self.assertEqual(1, browser.artifact_results['History.db tombstones'].count)

    def test_a_deleted_page_keeps_its_url(self):
        (record,), _ = self.deletions([(T0, T0, 'https://example.net/')])
        self.assertEqual('https://example.net/', record.url)

    def test_the_timezone_is_applied_to_both_times(self):
        (record,), _ = self.deletions([(T0, T0 + 1, None)], timezone=zoneinfo.ZoneInfo('Asia/Tokyo'))
        self.assertEqual(9, record.timestamp.utcoffset().total_seconds() / 3600)
        self.assertIn('start_time 2024-01-15T19:00:00.250+09:00', record.value)

    def test_a_time_that_is_not_a_time_is_shown_as_stored(self):
        folder = self.make_db('Safari')
        conn = sqlite3.connect(os.path.join(folder, 'History.db'))
        conn.execute("INSERT INTO history_tombstones (start_time, end_time) VALUES ('soon', 1e300)")
        conn.commit()
        conn.close()
        (record,) = self.parse(folder).parsed_artifacts
        self.assertIsNone(record.timestamp)
        self.assertIn("start_time could not be read (stored value: 'soon')", record.value)
        self.assertIn('end_time could not be read (stored value: 1e+300)', record.value)

    def test_columns_of_newer_versions_are_kept(self):
        folder = os.path.join(self.root, 'Safari')
        os.makedirs(folder)
        conn = sqlite3.connect(os.path.join(folder, 'History.db'))
        conn.execute(VISITS)
        conn.execute('CREATE TABLE history_tombstones (id INTEGER PRIMARY KEY, start_time REAL, '
                     'end_time REAL, url TEXT, generation INTEGER, udid TEXT, attributes INTEGER)')
        conn.execute("INSERT INTO history_tombstones VALUES (1, ?, ?, NULL, 7, 'INVENTED-UDID', 0)", (T0, T0))
        conn.commit()
        conn.close()
        (record,) = self.parse(folder).parsed_artifacts
        self.assertTrue(record.value.endswith("attributes 0; generation 7; id 1; udid 'INVENTED-UDID'"))

    def test_another_programs_database_gives_no_deletions(self):
        folder = os.path.join(self.root, 'Other')
        os.makedirs(folder)
        conn = sqlite3.connect(os.path.join(folder, 'History.db'))
        conn.execute(TOMBSTONES)
        conn.execute('INSERT INTO history_tombstones (start_time, end_time) VALUES (?, ?)', (T0, T0))
        conn.commit()
        conn.close()
        browser = self.parse(folder)
        self.assertEqual([], browser.parsed_artifacts)
        self.assertEqual(ARTIFACT_STATUS_FAILED, browser.artifact_results['History.db'].status)
        self.assertEqual(0, browser.artifact_results['History.db tombstones'].count)

    def test_a_database_without_the_table_has_none(self):
        folder = self.make_db('Safari', items=[(1, 'https://example.com/', 1)],
                              visits=[{'history_item': 1, 'visit_time': T0}])
        conn = sqlite3.connect(os.path.join(folder, 'History.db'))
        conn.execute('DROP TABLE history_tombstones')
        conn.commit()
        conn.close()
        browser = self.parse(folder)
        self.assertEqual(0, browser.artifact_results['History.db tombstones'].count)

    def test_the_history_filter_selects_them(self):
        folder = self.make_db('Safari', tombstones=[(T0, T0 + 1, None)])
        for only, expected in (('history', 1), ('downloads', 0)):
            with self.subTest(only=only):
                session = AnalysisSession(input_path=folder, timezone=UTC, temp_dir=self.root)
                session.artifact_filter = ArtifactFilter(only=[only])
                session.progress_mode = 'none'
                self.assertTrue(session.run())
                self.assertEqual(expected, sum(r.row_type == 'history deletion'
                                               for r in session.parsed_artifacts))


class TestOutputs(SafariTestCase):
    """The same visits reach all three report types."""

    def setUp(self):
        super().setUp()
        folder = self.make_db(
            'Safari', items=[(1, 'https://example.com/', 4)],
            visits=[{'history_item': 1, 'visit_time': T0, 'title': 'Example', 'origin': 1},
                    {'history_item': 1, 'visit_time': T0 + 60, 'title': None},
                    {'history_item': 9, 'visit_time': None, 'title': None}],
            tombstones=[(T0, T0 + 3600, 'https://example.net/')])
        self.session = AnalysisSession(input_path=folder, timezone=UTC, temp_dir=self.root)
        self.session.progress_mode = 'none'
        self.assertTrue(self.session.run())

    def test_jsonl(self):
        path = os.path.join(self.root, 'out.jsonl')
        self.session.generate_jsonl(path)
        records = [json.loads(line) for line in
                   pathlib.Path(path).read_text(encoding='utf-8').splitlines()]
        records = [r for r in records if r.get('data_type') == 'safari:history:page_visited']
        self.assertEqual(3, len(records))
        record = next(r for r in records if r.get('title') == 'Example')
        self.assertEqual('2024-01-15T10:00:00.250+00:00', record['datetime'])
        self.assertEqual('Safari History', record['source_long'])
        self.assertEqual(SAFARI_VISIT_ORIGINS[1], record['visit_source'])
        self.assertNotIn('url_hidden', record)  # Safari doesn't record it
        (untimed,) = [r for r in records if 'url' not in r]
        self.assertEqual('Not a time', untimed['timestamp_desc'])

    def test_jsonl_deletion(self):
        path = os.path.join(self.root, 'out.jsonl')
        self.session.generate_jsonl(path)
        (record,) = [r for r in map(json.loads, pathlib.Path(path).read_text(encoding='utf-8').splitlines())
                     if r.get('data_type') == 'safari:history:deletion']
        self.assertEqual('2024-01-15T11:00:00.250+00:00', record['datetime'])
        self.assertEqual('End Time', record['timestamp_desc'])
        self.assertEqual('https://example.net/', record['url'])
        self.assertEqual('Safari History', record['source_long'])
        self.assertTrue(record['message'].startswith('Deleted history for https://example.net/: start_time'))

    def test_sqlite(self):
        path = os.path.join(self.root, 'out.sqlite')
        self.session.generate_sqlite(path)
        conn = sqlite3.connect(path)
        self.addCleanup(conn.close)
        rows = conn.execute(
            "SELECT timestamp, url, title, visit_source, visit_count, typed_count, url_hidden, transition, value "
            "FROM timeline WHERE type = 'url' ORDER BY visit_id").fetchall()
        self.assertEqual(('2024-01-15T10:00:00.250+00:00', 'https://example.com/', 'Example',
                          SAFARI_VISIT_ORIGINS[1], 4, None, None, None, None), rows[0])
        self.assertEqual(3, len(rows))
        self.assertEqual((None, None), rows[2][:2])
        self.assertIn('Visit time could not be read', rows[2][-1])
        (deletion,) = conn.execute(
            "SELECT timestamp, url, title, value, interpretation FROM timeline WHERE type = 'history deletion'")
        self.assertEqual(('2024-01-15T11:00:00.250+00:00', 'https://example.net/', 'Deleted history'),
                         deletion[:3])
        self.assertTrue(deletion[3].startswith('start_time 2024-01-15T10:00:00.250+00:00'))
        self.assertIsNone(deletion[4])

    def test_xlsx(self):
        path = os.path.join(self.root, 'out.xlsx')
        with open(path, 'wb') as f:
            self.session.generate_excel(f)
        book = openpyxl.load_workbook(path, read_only=True)
        self.addCleanup(book.close)
        rows = [row for row in book['Timeline'].iter_rows(values_only=True) if row[0] == 'url']
        self.assertEqual(3, len(rows))
        self.assertIn('https://example.com/', [row[2] for row in rows])
        self.assertIn(SAFARI_VISIT_ORIGINS[1], [row[8] for row in rows])
        self.assertTrue(any('Visit time could not be read' in (row[4] or '') for row in rows))
        (deletion,) = [row for row in book['Timeline'].iter_rows(values_only=True)
                       if row[0] == 'history deletion']
        self.assertEqual(('https://example.net/', 'Deleted history'), deletion[2:4])
        self.assertTrue(deletion[4].startswith('start_time 2024-01-15T10:00:00.250+00:00'))


if __name__ == '__main__':
    unittest.main()
