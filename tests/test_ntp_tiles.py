import datetime
import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

import openpyxl

from pyhindsight import utils
from pyhindsight.analysis import AnalysisSession, HindsightEncoder
from pyhindsight.browsers.chrome import Chrome
from pyhindsight.browsers.webbrowser import ParseResult

UTC = datetime.timezone.utc

META = '''CREATE TABLE meta(key LONGVARCHAR NOT NULL UNIQUE PRIMARY KEY, value LONGVARCHAR);
          INSERT INTO meta VALUES ('version', '{v}'), ('last_compatible_version', '{v}');'''

# The three schemas seen in the test corpus (components/history/core/browser/top_sites_database.cc).
SCHEMA_V5 = 'CREATE TABLE top_sites(url TEXT NOT NULL PRIMARY KEY,url_rank INTEGER NOT NULL,title TEXT NOT NULL)'
SCHEMA_V4 = 'CREATE TABLE top_sites (url LONGVARCHAR PRIMARY KEY,url_rank INTEGER,title LONGVARCHAR,redirects LONGVARCHAR)'
SCHEMA_V3 = ('CREATE TABLE thumbnails (url LONGVARCHAR PRIMARY KEY,url_rank INTEGER,title LONGVARCHAR,'
             'thumbnail BLOB,redirects LONGVARCHAR,boring_score DOUBLE DEFAULT 1.0,good_clipping INTEGER DEFAULT 0,'
             'at_top INTEGER DEFAULT 0,last_updated INTEGER DEFAULT 0,load_completed INTEGER DEFAULT 0,'
             'last_forced INTEGER DEFAULT 0)')


class TopSitesTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.chrome = Chrome(self.tmp, version=[130], no_copy=True, timezone=UTC)

    def tearDown(self):
        self.chrome.remove_temp_dir()
        shutil.rmtree(self.tmp)

    def make_db(self, schema, version, insert, rows):
        con = sqlite3.connect(os.path.join(self.tmp, 'Top Sites'))
        con.execute(schema)
        con.executescript(META.format(v=version))
        con.executemany(insert, rows)
        con.commit()
        con.close()

    def parse(self):
        count = self.chrome.get_top_sites(self.tmp, 'Top Sites')
        return count, {r.url: r for r in self.chrome.parsed_artifacts}


class TestTopSites(TopSitesTests):

    def test_v5(self):
        self.make_db(SCHEMA_V5, 5, 'INSERT INTO top_sites VALUES (?, ?, ?)',
                     [('https://mail.google.com/', 0, 'Inbox'), ('https://news.google.com/', 1, 'Google News')])
        count, rows = self.parse()
        self.assertEqual(2, count)
        mail = rows['https://mail.google.com/']
        self.assertEqual('top site', mail.row_type)
        self.assertEqual('Inbox', mail.name)
        self.assertEqual('rank=0', mail.value)
        self.assertEqual(0, mail.rank)
        self.assertIsNone(mail.timestamp)
        self.assertEqual('Top Sites', mail.source_item)
        # Core parsers leave interpretation to plugins.
        self.assertIsNone(mail.interpretation)
        self.assertEqual('rank=1', rows['https://news.google.com/'].value)

    def test_v4_redirects(self):
        self.make_db(SCHEMA_V4, 4, 'INSERT INTO top_sites VALUES (?, ?, ?, ?)',
                     [('https://mail.google.com/mail/', 0, 'Gmail',
                       'https://gmail.com/ https://mail.google.com/mail/'),
                      ('https://chrome.google.com/webstore', 1, 'Web Store', 'https://chrome.google.com/webstore')])
        _, rows = self.parse()
        gmail = rows['https://mail.google.com/mail/']
        self.assertEqual('https://gmail.com/ https://mail.google.com/mail/', gmail.redirects)
        self.assertEqual('rank=0, redirects=https://gmail.com/ https://mail.google.com/mail/', gmail.value)
        self.assertIsNone(gmail.interpretation)
        # A chain of just the URL itself is not worth repeating.
        self.assertIsNone(rows['https://chrome.google.com/webstore'].redirects)
        self.assertEqual('rank=1', rows['https://chrome.google.com/webstore'].value)

    def test_v3_thumbnails_table_has_a_time(self):
        # From magnet.ctf_2018: 13169242037310004 is 2018-04-26 18:47:17.310004 UTC.
        self.make_db(SCHEMA_V3, 3, 'INSERT INTO thumbnails (url, url_rank, title, redirects, last_updated) '
                                   'VALUES (?, ?, ?, ?, ?)',
                     [('https://github.com/', 0, 'GitHub', 'https://github.com/', 13169242037310004),
                      ('https://golang.org/', 1, 'Go', 'https://golang.org/', 0)])
        _, rows = self.parse()
        github = rows['https://github.com/']
        self.assertEqual(datetime.datetime(2018, 4, 26, 18, 47, 17, 310004, tzinfo=UTC), github.timestamp)
        self.assertIsNone(github.interpretation)
        self.assertIsNone(rows['https://golang.org/'].timestamp)

    def forced(self, *times):
        """The rows for one forced URL, with this last_updated and last_forced."""
        self.make_db(SCHEMA_V3, 3, 'INSERT INTO thumbnails (url, url_rank, title, last_updated, last_forced) '
                                   'VALUES (?, ?, ?, ?, ?)', [('https://a.example/', -1, 'A', *times)])
        self.chrome.get_top_sites(self.tmp, 'Top Sites')
        return self.chrome.parsed_artifacts

    def test_v3_forced_url_has_a_row_for_each_time(self):
        # From sans.dfir_2018_for500-stack: requested after the thumbnail was updated.
        updated, requested = self.forced(13144629083489494, 13149272876014060)
        self.assertEqual(('top site', 'top site (thumbnail requested)'), (updated.row_type, requested.row_type))
        self.assertEqual(datetime.datetime(2017, 7, 15, 21, 51, 23, 489494, tzinfo=UTC), updated.timestamp)
        self.assertEqual(datetime.datetime(2017, 9, 7, 15, 47, 56, 14060, tzinfo=UTC), requested.timestamp)
        self.assertEqual({'rank=-1 (forced)'}, {updated.value, requested.value})
        updated, requested = (json.loads(json.dumps(r, cls=HindsightEncoder)) for r in (updated, requested))
        self.assertEqual(('Thumbnail Updated', 'Thumbnail Requested'),
                         (updated['timestamp_desc'], requested['timestamp_desc']))
        # Forced URLs are not in the most-visited list.
        self.assertEqual('Page Chrome wanted a thumbnail of "A" (https://a.example/) [rank=-1 (forced)]',
                         requested['message'])
        self.assertTrue(requested['forced'])

    def test_v3_forced_time_that_is_not_a_time(self):
        row, = self.forced(0, 'x')
        self.assertIsNone(row.timestamp)
        self.assertEqual("rank=-1 (forced), unreadable_last_forced='x'", row.value)

    def test_v3_ranked_url_is_not_forced(self):
        self.make_db(SCHEMA_V3, 3, 'INSERT INTO thumbnails (url, url_rank, title, last_updated) VALUES (?, ?, ?, ?)',
                     [('https://a.example/', 0, 'A', 13169242037310004)])
        count, rows = self.parse()
        self.assertEqual((1, 'rank=0'), (count, rows['https://a.example/'].value))
        encoded = json.loads(json.dumps(rows['https://a.example/'], cls=HindsightEncoder))
        self.assertNotIn('forced', encoded)
        self.assertTrue(encoded['message'].startswith('Most visited site'))

    def test_a_database_without_a_table_says_why(self):
        self.make_db('CREATE TABLE other(a)', 5, 'INSERT INTO other VALUES (?)', [])
        self.assertIsNone(self.chrome.get_top_sites(self.tmp, 'Top Sites'))
        self.assertIn('no top_sites or thumbnails table', self.chrome.last_open_failure[1])

    def test_unreadable_preferences_say_why(self):
        for text, reason in (('\0\0', 'Expecting value'), ('[]', 'not a JSON object')):
            with self.subTest(text=text), open(os.path.join(self.tmp, 'Preferences'), 'w') as f:
                f.write(text)
                f.flush()
                self.assertIsNone(self.chrome.get_ntp_custom_links(self.tmp, 'Preferences'))
                self.assertIn(reason, self.chrome.last_open_failure[1])

    def test_unranked_url(self):
        self.make_db(SCHEMA_V5, 5, 'INSERT INTO top_sites VALUES (?, ?, ?)', [('https://new.example/', -1, 'New')])
        _, rows = self.parse()
        self.assertEqual('rank=-1 (unranked)', rows['https://new.example/'].value)
        self.assertIsNone(rows['https://new.example/'].interpretation)

    def test_null_values_stay_empty(self):
        self.make_db(SCHEMA_V4, 4, 'INSERT INTO top_sites VALUES (?, ?, ?, ?)',
                     [('https://a.example/', None, None, None), ('https://b.example/', 1, '', '')])
        _, rows = self.parse()
        a, b = rows['https://a.example/'], rows['https://b.example/']
        self.assertIsNone(a.rank)
        self.assertIsNone(a.redirects)
        self.assertIsNone(a.value)
        self.assertEqual('Most visited site (https://a.example/)',
                         json.loads(json.dumps(a, cls=HindsightEncoder))['message'])
        # A stored empty string is kept as it is, not turned into NULL.
        self.assertEqual('', b.redirects)
        self.assertEqual('rank=1, redirects=', b.value)
        self.assertEqual('Most visited site "" (https://b.example/) [rank=1, redirects=]',
                         json.loads(json.dumps(b, cls=HindsightEncoder))['message'])

    def test_malformed_values_keep_the_row(self):
        # A REAL or TEXT left in an INTEGER column by a damaged or edited database.
        self.make_db(SCHEMA_V3, 3, 'INSERT INTO thumbnails (url, url_rank, title, last_updated) VALUES (?, ?, ?, ?)',
                     [('https://a.example/', 1.5, 'A', 0), ('https://b.example/', 'abc', 'B', 'not a time'),
                      ('https://c.example/', 2, 'C', 13169242037310004)])
        count, rows = self.parse()
        self.assertEqual(3, count)
        self.assertEqual('rank=1.5', rows['https://a.example/'].value)
        b = rows['https://b.example/']
        self.assertEqual("rank='abc', unreadable_last_updated='not a time'", b.value)
        # An unreadable time stays empty rather than becoming the 1970 epoch.
        self.assertIsNone(b.timestamp)
        encoded = json.loads(json.dumps(b, cls=HindsightEncoder))
        self.assertEqual('Not a time', encoded['timestamp_desc'])
        self.assertEqual('not a time', encoded['unreadable_last_updated'])
        self.assertEqual('rank=2', rows['https://c.example/'].value)
        self.assertIsNotNone(rows['https://c.example/'].timestamp)

    def test_time_too_large_to_convert_is_unreadable(self):
        # to_datetime would give datetime.max (year 9999) for this rather than failing.
        self.make_db(SCHEMA_V3, 3, 'INSERT INTO thumbnails (url, url_rank, title, last_updated) VALUES (?, ?, ?, ?)',
                     [('https://a.example/', 0, 'A', 9223372036854775807)])
        _, rows = self.parse()
        a = rows['https://a.example/']
        self.assertIsNone(a.timestamp)
        self.assertEqual(9223372036854775807, a.unreadable_last_updated)
        self.assertEqual('rank=0, unreadable_last_updated=9223372036854775807', a.value)
        self.assertEqual('Not a time', json.loads(json.dumps(a, cls=HindsightEncoder))['timestamp_desc'])

    def test_non_text_url_keeps_the_row(self):
        # Invalid UTF-8 comes back from SQLite as bytes; it must not stop the hostname pass.
        self.make_db(SCHEMA_V5, 5, 'INSERT INTO top_sites VALUES (?, ?, ?)',
                     [(b'https://a.example/\xff', 0, 'A'), ('https://c.example/', 1, 'C')])
        count, rows = self.parse()
        self.assertEqual(2, count)
        self.assertIn(b'https://a.example/\xff', rows)
        self.assertEqual({'c.example'}, set(self.chrome.get_clean_hostnames()))

    def test_rows_read_before_an_error_are_delivered(self):
        self.make_db(SCHEMA_V5, 5, 'INSERT INTO top_sites VALUES (?, ?, ?)',
                     [('https://mail.google.com/', 0, 'Inbox'), ('https://news.google.com/', 1, 'Google News')])

        class FailingCursor:
            """Yields the first row, then fails as a damaged page would."""
            def __init__(self, cursor):
                self.cursor = cursor

            def __iter__(self):
                yield next(iter(self.cursor))
                raise sqlite3.DatabaseError('database disk image is malformed')

            def fetchall(self):
                raise sqlite3.DatabaseError('database disk image is malformed')

        class FailingConnection:
            def __init__(self, conn):
                self.conn = conn

            def execute(self, sql, *args):
                cursor = self.conn.execute(sql, *args)
                return FailingCursor(cursor) if sql.startswith('SELECT url') else cursor

            def close(self):
                self.conn.close()

        real_open = utils.open_sqlite_db
        with mock.patch.object(utils, 'open_sqlite_db',
                               lambda *args: FailingConnection(real_open(*args))):
            with self.assertRaises(sqlite3.DatabaseError):
                self.chrome.get_top_sites(self.tmp, 'Top Sites')
        self.assertEqual(['https://mail.google.com/'], [r.url for r in self.chrome.parsed_artifacts])

    def test_missing_table_is_a_failed_artifact(self):
        sqlite3.connect(os.path.join(self.tmp, 'Top Sites')).close()
        self.assertIsNone(self.chrome.get_top_sites(self.tmp, 'Top Sites'))


class TestCustomLinks(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.chrome = Chrome(self.tmp, version=[130], no_copy=True, timezone=UTC)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def parse(self, prefs):
        with open(os.path.join(self.tmp, 'Preferences'), 'w', encoding='utf-8') as f:
            f.write(prefs if isinstance(prefs, str) else json.dumps(prefs))
        count = self.chrome.get_ntp_custom_links(self.tmp, 'Preferences')
        return count, self.chrome.parsed_artifacts

    def test_desktop_and_mobile_lists(self):
        count, rows = self.parse({
            'custom_links': {'initialized': True, 'list': [
                {'url': 'https://mail.google.com/', 'title': 'Gmail', 'isMostVisited': True},
                {'url': 'https://example.org/', 'title': 'Example', 'isMostVisited': False}]},
            'custom_links_mobile': {'list': [{'url': 'https://m.example.org/', 'title': 'Mobile'}]}})
        self.assertEqual(ParseResult(3), count)
        gmail, example, mobile = rows

        self.assertEqual('ntp custom link', gmail.row_type)
        self.assertIsNone(gmail.timestamp)
        self.assertEqual('Gmail', gmail.name)
        self.assertEqual('list_index=0, is_most_visited=true, pref_name=custom_links.list', gmail.value)
        self.assertTrue(gmail.is_most_visited)
        # Core parsers leave interpretation to plugins.
        self.assertIsNone(gmail.interpretation)
        self.assertEqual('Preferences', gmail.source_item)

        self.assertEqual('list_index=1, is_most_visited=false, pref_name=custom_links.list', example.value)
        self.assertIsNone(example.interpretation)

        self.assertEqual('custom_links_mobile.list', mobile.pref_name)
        self.assertEqual(0, mobile.list_index)

    def test_hidden_list_and_auto_removal_flag(self):
        # Chrome 158: switching to "Most visited sites" keeps the list and sets custom_links_visible false.
        _, rows = self.parse({
            'custom_links': {'initialized': True, 'list': [
                {'url': 'https://example.org/', 'title': 'Example', 'isMostVisited': False}]},
            'custom_links_mobile': {'list': [{'url': 'https://m.example.org/', 'title': 'Mobile',
                                              'isMostVisited': True}]},
            'ntp': {'custom_links_visible': False, 'shortcuts_auto_removal_disabled': True}})
        desktop, mobile = rows
        self.assertEqual('list_index=0, is_most_visited=false, pref_name=custom_links.list, '
                         'custom_links_visible=false, shortcuts_auto_removal_disabled=true', desktop.value)
        self.assertIs(False, desktop.custom_links_visible)
        self.assertIs(True, desktop.shortcuts_auto_removal_disabled)
        # The ntp.* prefs describe the desktop New Tab Page only.
        self.assertEqual('list_index=0, is_most_visited=true, pref_name=custom_links_mobile.list', mobile.value)
        self.assertIsNone(mobile.custom_links_visible)
        self.assertIsNone(mobile.shortcuts_auto_removal_disabled)

    def test_visible_list(self):
        _, rows = self.parse({
            'custom_links': {'list': [{'url': 'https://example.org/', 'title': 'Example', 'isMostVisited': True}]},
            'ntp': {'custom_links_visible': True}})
        self.assertEqual('list_index=0, is_most_visited=true, pref_name=custom_links.list, '
                         'custom_links_visible=true', rows[0].value)
        self.assertIsNone(rows[0].interpretation)

    def test_missing_fields_stay_empty(self):
        # Chrome reads a missing isMostVisited as false, but the file did not say so.
        _, rows = self.parse({'custom_links_mobile': {'list': [{'url': 'https://m.example.org/'}]}})
        mobile = rows[0]
        self.assertIsNone(mobile.is_most_visited)
        self.assertIsNone(mobile.title)
        self.assertEqual('list_index=0, pref_name=custom_links_mobile.list', mobile.value)
        encoded = json.loads(json.dumps(mobile, cls=HindsightEncoder))
        self.assertNotIn('is_most_visited', encoded)
        self.assertEqual('New Tab Page shortcut (https://m.example.org/) '
                         '[list_index=0, pref_name=custom_links_mobile.list]', encoded['message'])

    def test_malformed_entries_cost_only_themselves(self):
        result, rows = self.parse({
            # A wrong type for one list does not lose the other; it is an unparsed source.
            'custom_links': ['not', 'a', 'dict'],
            'custom_links_mobile': {'list': [
                {'url': 'https://m.example.org/', 'title': 'Mobile', 'isMostVisited': 'yes'},
                'not a link',
                {'url': 123, 'title': ['x'], 'isMostVisited': False}]}})
        self.assertEqual(ParseResult(count=2, unparsed_sources=1, unparsed_records=1), result)
        first, third = rows
        self.assertEqual('list_index=0, is_most_visited="yes", pref_name=custom_links_mobile.list', first.value)
        # Indexes follow the list, so the unreadable entry still takes its place.
        self.assertEqual(2, third.list_index)
        # A non-string URL or title is shown as its JSON text, so the outputs can write it.
        self.assertEqual(('123', '["x"]'), (third.url, third.name))

    def test_null_list_is_unparsed(self):
        # A pref present as null is the wrong type; only a missing one is skipped.
        self.assertEqual(ParseResult(count=0, unparsed_sources=2),
                         self.parse({'custom_links': {'list': None}, 'custom_links_mobile': None})[0])

    def test_half_surrogate_escape_is_shown_as_written(self):
        # \ud800 decodes to a string UTF-8 cannot encode, which would fail XLSX and SQLite.
        _, rows = self.parse('{"custom_links": {"list": [{"url": "https://a.example/\\ud800", '
                             '"title": "x\\udc00y", "isMostVisited": false}]}}')
        self.assertEqual(('https://a.example/\\ud800', 'x\\udc00y'), (rows[0].url, rows[0].name))

    def test_preferences_that_are_not_an_object_is_a_failed_artifact(self):
        self.assertIsNone(self.parse('[1, 2]')[0])

    def test_no_custom_links_is_zero_rows(self):
        self.assertEqual((ParseResult(0), []), self.parse({'custom_links': {'list': []}, 'ntp': {}}))
        self.assertEqual(ParseResult(0), self.parse({})[0])

    def test_unreadable_preferences_is_a_failed_artifact(self):
        self.assertIsNone(self.parse('{not json')[0])


class TestOutputs(TopSitesTests):

    def session(self):
        self.make_db(SCHEMA_V5, 5, 'INSERT INTO top_sites VALUES (?, ?, ?)', [('https://mail.google.com/', 0, 'Inbox')])
        self.chrome.get_top_sites(self.tmp, 'Top Sites')
        with open(os.path.join(self.tmp, 'Preferences'), 'w', encoding='utf-8') as f:
            json.dump({'custom_links': {'list': [{'url': 'https://example.org/', 'title': 'Example',
                                                  'isMostVisited': False}]}}, f)
        self.chrome.get_ntp_custom_links(self.tmp, 'Preferences')
        return self.wrap()

    def wrap(self):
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

    def test_jsonl(self):
        session = self.session()
        top, link = (json.loads(json.dumps(r, cls=HindsightEncoder)) for r in session.parsed_artifacts)
        self.assertEqual('chrome:ntp:top_site', top['data_type'])
        self.assertEqual('Not a time', top['timestamp_desc'])
        self.assertEqual('Most visited site "Inbox" (https://mail.google.com/) [rank=0]', top['message'])
        self.assertEqual(0, top['rank'])
        self.assertNotIn('interpretation', top)
        self.assertEqual('chrome:ntp:custom_link', link['data_type'])
        self.assertEqual('Not a time', link['timestamp_desc'])
        self.assertEqual('New Tab Page shortcut "Example" (https://example.org/) '
                         '[list_index=0, is_most_visited=false, pref_name=custom_links.list]', link['message'])
        self.assertEqual((0, False, 'custom_links.list'),
                         (link['list_index'], link['is_most_visited'], link['pref_name']))
        self.assertNotIn('interpretation', link)

    def test_xlsx(self):
        buffer = io.BytesIO()
        self.session().generate_excel(buffer)
        buffer.seek(0)
        timeline = openpyxl.load_workbook(buffer)['Timeline']
        rows = {r[0]: r for r in timeline.iter_rows(min_row=3, values_only=True)
                if r[0] in ('top site', 'ntp custom link')}
        self.assertEqual(('https://mail.google.com/', 'Inbox', 'rank=0', None), rows['top site'][2:6])
        self.assertEqual(('https://example.org/', 'Example',
                          'list_index=0, is_most_visited=false, pref_name=custom_links.list', None),
                         rows['ntp custom link'][2:6])

    def test_xlsx_null_values_are_blank_cells(self):
        self.chrome.parsed_artifacts.append(
            Chrome.NtpCustomLinkItem(self.tmp, None, None, 0, None, 'custom_links.list'))
        buffer = io.BytesIO()
        self.wrap().generate_excel(buffer)
        buffer.seek(0)
        timeline = openpyxl.load_workbook(buffer)['Timeline']
        rows = [r for r in timeline.iter_rows(min_row=3, values_only=True) if r[0] == 'ntp custom link']
        # The row is written in full: the cells after the empty ones are still there.
        self.assertEqual([('ntp custom link', None, None, None, 'list_index=0, pref_name=custom_links.list',
                           None, self.tmp)], [r[:7] for r in rows])

    @staticmethod
    def sqlite_rows(session, query):
        directory = tempfile.mkdtemp()
        try:
            db_path = os.path.join(directory, 'output.sqlite')
            session.generate_sqlite(db_path)
            con = sqlite3.connect(db_path)
            try:
                return con.execute(query).fetchall()
            finally:
                con.close()
        finally:
            shutil.rmtree(directory, ignore_errors=True)

    def test_sqlite(self):
        rows = self.sqlite_rows(self.session(), "SELECT type, timestamp, url, title, value, interpretation "
                                                "FROM timeline WHERE type IN ('top site', 'ntp custom link') "
                                                "ORDER BY type")
        self.assertEqual([('ntp custom link', None, 'https://example.org/', 'Example',
                           'list_index=0, is_most_visited=false, pref_name=custom_links.list', None),
                          ('top site', None, 'https://mail.google.com/', 'Inbox', 'rank=0', None)], rows)

    def test_sqlite_timestamp_is_iso_8601_with_offset(self):
        self.make_db(SCHEMA_V3, 3, 'INSERT INTO thumbnails (url, url_rank, title, last_updated) VALUES (?, ?, ?, ?)',
                     [('https://github.com/', 0, 'GitHub', 13169242037310004)])
        self.chrome.get_top_sites(self.tmp, 'Top Sites')
        rows = self.sqlite_rows(self.wrap(), "SELECT timestamp FROM timeline WHERE type = 'top site'")
        self.assertEqual([('2018-04-26T18:47:17.310004+00:00',)], rows)


if __name__ == '__main__':
    unittest.main()
