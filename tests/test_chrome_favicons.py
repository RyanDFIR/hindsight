"""Chrome's Favicons database: the pages it stored an icon for (#330)."""
import datetime
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
import zoneinfo

import openpyxl

from pyhindsight import utils
from pyhindsight.analysis import AnalysisSession, HindsightEncoder
from pyhindsight.artifact_filter import ArtifactFilter
from pyhindsight.browsers.chrome import Chrome

UTC = datetime.timezone.utc

# Schema v9 (components/favicon/core/favicon_database.cc). v8 has no page_url_type.
MAPPING_V9 = ('CREATE TABLE icon_mapping(id INTEGER PRIMARY KEY,page_url LONGVARCHAR,'
              'icon_id INTEGER,page_url_type INTEGER DEFAULT 0)')
MAPPING_V8 = 'CREATE TABLE icon_mapping(id INTEGER PRIMARY KEY,page_url LONGVARCHAR NOT NULL,icon_id INTEGER)'
FAVICONS = 'CREATE TABLE favicons(id INTEGER PRIMARY KEY,url LONGVARCHAR NOT NULL,icon_type INTEGER DEFAULT 1)'
BITMAPS = ('CREATE TABLE favicon_bitmaps(id INTEGER PRIMARY KEY,icon_id INTEGER NOT NULL,last_updated INTEGER DEFAULT 0,'
           'image_data BLOB,width INTEGER DEFAULT 0,height INTEGER DEFAULT 0,last_requested INTEGER DEFAULT 0)')

EARLY = datetime.datetime(2025, 3, 1, 12, 0, 0, 123456, tzinfo=UTC)
LATE = datetime.datetime(2025, 3, 9, 12, 0, 0, 654321, tzinfo=UTC)


def webkit(when):
    return (when - utils.WEBKIT_EPOCH) // datetime.timedelta(microseconds=1)


class _FaviconsCase(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.chrome = Chrome(self.tmp, version=[130], no_copy=True, timezone=UTC)
        self.addCleanup(self.chrome.remove_temp_dir)

    def make_db(self, mappings=(), icons=(), bitmaps=(), mapping_schema=MAPPING_V9, tables=(FAVICONS, BITMAPS)):
        con = sqlite3.connect(os.path.join(self.tmp, 'Favicons'))
        for schema in (mapping_schema, *tables):
            con.execute(schema)
        for table, columns, rows in (
                ('icon_mapping', 'page_url, icon_id' + (', page_url_type' if mapping_schema == MAPPING_V9 else ''),
                 mappings),
                ('favicons', 'id, url, icon_type', icons),
                ('favicon_bitmaps', 'icon_id, width, last_updated, last_requested', bitmaps)):
            if rows:
                con.executemany(f'INSERT INTO {table} ({columns}) VALUES ({",".join("?" * len(rows[0]))})', rows)
        con.commit()
        con.close()

    def parse(self):
        result = self.chrome.get_favicons(self.tmp, 'Favicons')
        return result, {item.url: item for item in self.chrome.parsed_artifacts}


class TestParsing(_FaviconsCase):

    def test_a_page_is_one_row_dated_to_its_latest_icon(self):
        self.make_db(
            mappings=[('https://shop.example/', 1, 0), ('https://shop.example/', 2, 0)],
            icons=[(1, 'https://shop.example/favicon.ico', 1), (2, 'https://shop.example/touch.png', 2)],
            bitmaps=[(1, 16, webkit(EARLY), 0), (1, 32, webkit(EARLY), 0), (2, 180, webkit(LATE), 0)])
        result, rows = self.parse()
        self.assertEqual(1, result.count)
        item = rows['https://shop.example/']
        self.assertEqual('url (from favicons)', item.row_type)
        self.assertEqual(LATE, item.timestamp)
        self.assertEqual(['https://shop.example/favicon.ico', 'https://shop.example/touch.png'], item.icon_urls)
        self.assertEqual('timestamp=icon last_updated, page_url_type=regular, icon_types=favicon touch-icon, '
                         'icon_urls=https://shop.example/favicon.ico https://shop.example/touch.png', item.value)
        self.assertEqual('Favicons', item.source_item)
        # Core parsers leave interpretation to plugins.
        self.assertIsNone(item.interpretation)

    def test_the_latest_icon_is_picked_across_a_clock_change(self):
        # 01:50 EDT is before 01:10 EST, though its clock time is later.
        before = datetime.datetime(2025, 11, 2, 5, 50, 0, 123456, tzinfo=UTC)
        after = datetime.datetime(2025, 11, 2, 6, 10, 0, 654321, tzinfo=UTC)
        self.chrome.timezone = zoneinfo.ZoneInfo('America/New_York')
        self.make_db(mappings=[('https://a.example/', 1, 0)], icons=[(1, 'https://a.example/favicon.ico', 1)],
                     bitmaps=[(1, 16, webkit(before), 0), (1, 32, webkit(after), 0)])
        _, rows = self.parse()
        self.assertEqual('2025-11-02T01:10:00.654321-05:00', rows['https://a.example/'].timestamp.isoformat())

    def test_pages_sharing_an_icon_each_have_a_row(self):
        self.make_db(
            mappings=[('https://shop.example/a', 1, 0), ('https://shop.example/b', 1, 1)],
            icons=[(1, 'https://shop.example/favicon.ico', 1)], bitmaps=[(1, 16, webkit(EARLY), 0)])
        _, rows = self.parse()
        self.assertEqual({'https://shop.example/a': 'regular', 'https://shop.example/b': 'redirect'},
                         {url: item.page_url_type for url, item in rows.items()})

    def test_an_on_demand_icon_is_dated_to_its_last_request_and_says_so(self):
        self.make_db(mappings=[('https://never-visited.example/', 1, 0)],
                     icons=[(1, 'https://never-visited.example/favicon.ico', 1)],
                     bitmaps=[(1, 16, 0, webkit(EARLY))])
        _, rows = self.parse()
        item = rows['https://never-visited.example/']
        self.assertEqual(EARLY, item.timestamp)
        self.assertIsNone(item.last_updated)
        self.assertIn('timestamp=icon last_requested', item.value)

    def test_a_page_whose_icon_has_no_time_is_kept_without_one(self):
        # last_updated 0: Chrome will fetch the icon again.
        self.make_db(mappings=[('https://a.example/', 1, 0), ('https://no-icon.example/', 9, 0)],
                     icons=[(1, 'https://a.example/favicon.ico', 1)], bitmaps=[(1, 16, 0, 0)])
        _, rows = self.parse()
        self.assertIsNone(rows['https://a.example/'].timestamp)
        self.assertIn('timestamp=none recorded', rows['https://a.example/'].value)
        # A mapping whose icon is gone still names a page.
        self.assertIsNone(rows['https://no-icon.example/'].icon_urls)

    def test_a_small_time_is_still_webkit_microseconds(self):
        # 1700000000 is November 2023 in Unix seconds, but this column is never in those.
        self.make_db(mappings=[('https://a.example/', 1, 0), ('https://b.example/', 2, 0)],
                     icons=[(1, 'https://a.example/favicon.ico', 1), (2, 'https://b.example/favicon.ico', 1)],
                     bitmaps=[(1, 16, 1700000000, 0), (2, 16, 0, 1700000000000)])
        _, rows = self.parse()
        for url, stored in (('https://a.example/', 1700000000), ('https://b.example/', 1700000000000)):
            with self.subTest(url=url):
                self.assertEqual(utils.WEBKIT_EPOCH + datetime.timedelta(microseconds=stored), rows[url].timestamp)

    def test_a_table_that_cannot_be_joined_does_not_cost_the_pages(self):
        no_id = 'CREATE TABLE favicons(url LONGVARCHAR,icon_type INTEGER)'
        no_icon_id = 'CREATE TABLE favicon_bitmaps(last_updated INTEGER,last_requested INTEGER)'
        for tables, icon_urls, time in (
                ((no_id, BITMAPS), None, EARLY),
                ((FAVICONS, no_icon_id), ['https://a.example/favicon.ico'], None)):
            with self.subTest(tables=tables):
                self.make_db(
                    mappings=[('https://a.example/', 1, 0)], tables=tables,
                    icons=[(1, 'https://a.example/favicon.ico', 1)] if FAVICONS in tables else (),
                    bitmaps=[(1, 16, webkit(EARLY), 0)] if BITMAPS in tables else ())
                self.chrome.parsed_artifacts.clear()
                result, rows = self.parse()
                item = rows['https://a.example/']
                self.assertEqual((icon_urls, time), (item.icon_urls, item.timestamp))
                # The table that was left out is reported.
                self.assertEqual((1, 1), (result.count, result.unparsed_sources))
                os.remove(os.path.join(self.tmp, 'Favicons'))

    def test_an_unreadable_time_is_kept_and_is_not_a_date(self):
        self.make_db(mappings=[('https://a.example/', 1, 0), ('https://b.example/', 2, 0)],
                     icons=[(1, 'https://a.example/favicon.ico', 1), (2, 'https://b.example/favicon.ico', 1)],
                     bitmaps=[(1, 16, 'not a time', 0), (2, 16, 2 ** 62, 0), (2, 32, webkit(EARLY), 0)])
        _, rows = self.parse()
        self.assertIsNone(rows['https://a.example/'].timestamp)
        self.assertEqual(["last_updated='not a time'"], rows['https://a.example/'].unreadable_times)
        # The readable one is used, and the other still shown.
        self.assertEqual(EARLY, rows['https://b.example/'].timestamp)
        self.assertIn(f'last_updated={2 ** 62}', rows['https://b.example/'].value)

    def test_a_v8_database_without_later_columns(self):
        self.make_db(mappings=[('https://a.example/', 1)], mapping_schema=MAPPING_V8,
                     icons=[(1, 'https://a.example/favicon.ico', 1)],
                     tables=(FAVICONS, BITMAPS.replace(',last_requested INTEGER DEFAULT 0', '')))
        con = sqlite3.connect(os.path.join(self.tmp, 'Favicons'))
        con.execute('INSERT INTO favicon_bitmaps (icon_id, last_updated) VALUES (1, ?)', (webkit(EARLY),))
        con.commit()
        con.close()
        _, rows = self.parse()
        self.assertEqual(EARLY, rows['https://a.example/'].timestamp)
        self.assertNotIn('page_url_type', rows['https://a.example/'].value)

    def test_only_the_mapping_table_is_needed(self):
        self.make_db(mappings=[('https://a.example/', 1, 0)], tables=())
        _, rows = self.parse()
        self.assertEqual(['https://a.example/'], list(rows))

    def test_no_mapping_table_is_a_failure_not_a_count_of_zero(self):
        self.make_db(mapping_schema='CREATE TABLE other(id INTEGER)')
        self.assertIsNone(self.parse()[0])

    def test_a_mapping_with_no_page_url_is_counted_as_unparsed(self):
        self.make_db(mappings=[(None, 1, 0), ('https://a.example/', 1, 0)])
        result, rows = self.parse()
        self.assertEqual((1, 1), (result.count, result.unparsed_records))

    def test_unknown_codes_keep_their_number(self):
        self.make_db(mappings=[('https://a.example/', 1, 7)], icons=[(1, 'https://a.example/i.png', 64)])
        _, rows = self.parse()
        self.assertEqual('unknown (7)', rows['https://a.example/'].page_url_type)
        self.assertEqual(['unknown (64)'], rows['https://a.example/'].icon_types)

    def test_an_inline_icon_is_shortened_in_value_only(self):
        icon = 'data:image/png;base64,' + 'A' * 5000
        self.make_db(mappings=[('https://a.example/', 1, 0)], icons=[(1, icon, 1)])
        _, rows = self.parse()
        self.assertEqual([icon], rows['https://a.example/'].icon_urls)
        self.assertIn(f'icon_urls=data:image/png;base64,... ({len(icon)} characters)', rows['https://a.example/'].value)


class TestOutputs(_FaviconsCase):

    def setUp(self):
        super().setUp()
        self.make_db(mappings=[('https://dated.example/', 1, 0), ('https://undated.example/', 2, 0)],
                     icons=[(1, 'https://dated.example/favicon.ico', 1), (2, 'https://undated.example/i.ico', 1)],
                     bitmaps=[(1, 16, webkit(EARLY), 0), (2, 16, 0, 0)])
        _, self.rows = self.parse()
        self.session = AnalysisSession()
        self.session.timezone = UTC
        self.session.parsed_artifacts = self.chrome.parsed_artifacts

    def test_jsonl_does_not_call_it_a_visit(self):
        dated, undated = (json.loads(json.dumps(self.rows[url], cls=HindsightEncoder))
                          for url in ('https://dated.example/', 'https://undated.example/'))
        self.assertEqual('chrome:favicon:page', dated['data_type'])
        self.assertEqual('Favicon Last Updated', dated['timestamp_desc'])
        self.assertEqual('2025-03-01T12:00:00.123456+00:00', dated['datetime'])
        self.assertEqual(['https://dated.example/favicon.ico'], dated['icon_urls'])
        self.assertTrue(dated['message'].startswith('Icon stored for https://dated.example/ ['))
        self.assertEqual('Not a time', undated['timestamp_desc'])

    def test_sqlite(self):
        path = os.path.join(self.tmp, 'out.sqlite')
        self.session.generate_sqlite(path)
        con = sqlite3.connect(path)
        rows = con.execute('SELECT type, url, timestamp, value, source_item FROM timeline ORDER BY url').fetchall()
        con.close()
        self.assertEqual([('url (from favicons)', 'https://dated.example/'),
                          ('url (from favicons)', 'https://undated.example/')], [row[:2] for row in rows])
        self.assertTrue(rows[0][2].startswith('2025-03-01'))
        self.assertFalse(rows[1][2])
        self.assertIn('timestamp=icon last_updated', rows[0][3])
        self.assertEqual('Favicons', rows[0][4])

    def test_xlsx(self):
        path = os.path.join(self.tmp, 'out.xlsx')
        with open(path, 'wb') as f:
            self.session.generate_excel(f)
        workbook = openpyxl.load_workbook(path)
        rows = {row[2]: row for row in workbook['Timeline'].iter_rows(min_row=3, values_only=True) if row[2]}
        workbook.close()
        self.assertEqual('url (from favicons)', rows['https://dated.example/'][0])
        self.assertTrue(str(rows['https://dated.example/'][1]).startswith('2025-03-01'))
        self.assertIn('timestamp=none recorded', rows['https://undated.example/'][4])

    def test_selected_with_only_favicons(self):
        chrome = Chrome(self.tmp, version=[130], no_copy=True, timezone=UTC,
                        artifact_filter=ArtifactFilter(only=['favicons']))
        self.addCleanup(chrome.remove_temp_dir)
        chrome.process()
        self.assertEqual(2, len(chrome.parsed_artifacts))


if __name__ == '__main__':
    unittest.main()
