"""A cache record carries fields chosen for it, not the reader's objects (#337)."""
import datetime
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import types
import unittest
from unittest import mock

from pyhindsight import utils
from pyhindsight.analysis import HindsightEncoder
from pyhindsight.browsers import chrome
from pyhindsight.browsers.chrome import Chrome
from pyhindsight.browsers.firefox import Firefox
from pyhindsight.browsers.webbrowser import WebBrowser

UTC = datetime.timezone.utc
FIREFOX_FIXTURE = os.path.join('tests', 'fixtures', 'firefox')
CERTS = [b'leaf certificate bytes', b'intermediate certificate bytes']


class FakeMetadata:
    """Stands in for ccl's CachedMetadata, private address fields included."""

    def __init__(self, attributes, certs=CERTS):
        self.http_header_attributes = attributes
        self.http_header_declarations = {'HTTP/1.1 200'}
        self.request_time = datetime.datetime(2024, 5, 1, 12, 0, 0)
        self.response_time = datetime.datetime(2024, 5, 1, 12, 0, 1, 500000)
        self.certs = certs
        self._host_address = '203.0.113.7'
        self._host_port = 443

    def get_attribute(self, name):
        return [v for n, v in self.http_header_attributes if n == name]


class FakeProfile:
    """Stands in for ccl's ChromiumProfileFolder: one entry."""

    def __init__(self, key, metadata, data=b'body'):
        self.key, self.metadata, self.data = key, metadata, data
        self._cache = None

    def _lazy_load_cache(self):
        self._cache = types.SimpleNamespace(cache_keys=lambda: iter([self.key]), close=lambda: None)

    def _yield_cache_record(self, key, decompress, omit_data):
        yield types.SimpleNamespace(
            key=key, metadata=self.metadata, data=self.data, was_decompressed=False,
            metadata_location=None, data_location=None)


def chrome_cache_item(key, metadata, timezone=UTC):
    with tempfile.TemporaryDirectory() as tmp:
        cache_dir = os.path.join(tmp, 'Cache_Data')
        os.makedirs(cache_dir)
        open(os.path.join(cache_dir, 'index'), 'wb').close()
        browser = Chrome(tmp, timezone=timezone)
        with mock.patch.object(chrome.ccl_chromium_reader, 'ChromiumProfileFolder',
                               return_value=FakeProfile(key, metadata)):
            browser.get_cache(tmp, 'Cache_Data', row_type='cache')
    [item] = browser.parsed_artifacts
    return item


def jsonl(item):
    return json.loads(json.dumps(item, cls=HindsightEncoder))


ISOLATED_KEY = types.SimpleNamespace(
    raw_key='1/0/_dk_https://example.com https://example.com https://cdn.example/a.js',
    url='https://cdn.example/a.js', is_code_cache_key=False, credential_key='1',
    upload_data_identifier=0, isolation_key_top_frame_site='https://example.com',
    isolation_key_variable_part='https://example.com')

HEADERS = [('content-type', 'text/javascript'), ('vary', 'Accept-Encoding'),
           ('vary', 'Origin'), ('etag', '"abc"')]


class TestChromeHttpCacheRecord(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.item = chrome_cache_item(ISOLATED_KEY, FakeMetadata(HEADERS))
        cls.record = jsonl(cls.item)

    def test_the_reader_objects_are_not_written(self):
        for field in ('key', 'metadata', 'data', '_metadata', '_data'):
            self.assertNotIn(field, self.record)

    def test_the_cache_key_is_the_raw_key_string(self):
        self.assertEqual(ISOLATED_KEY.raw_key, self.record['cache_key'])

    def test_the_isolation_key_is_top_level(self):
        self.assertEqual('https://example.com', self.record['isolation_key_top_frame_site'])
        self.assertEqual('https://example.com', self.record['isolation_key_variable_part'])

    def test_the_response_facts_are_named_fields(self):
        self.assertEqual('HTTP/1.1 200', self.record['http_status'])
        self.assertEqual('203.0.113.7', self.record['server_ip'])
        self.assertEqual(443, self.record['server_port'])
        self.assertEqual('2024-05-01T12:00:01.500000+00:00', self.record['response_time'])

    def test_certificates_are_fingerprints_in_chain_order(self):
        self.assertEqual([hashlib.sha256(c).hexdigest() for c in CERTS],
                         self.record['cert_sha256'])

    def test_headers_are_json_and_keep_repeated_values(self):
        self.assertEqual({'content-type': ['text/javascript'],
                          'vary': ['Accept-Encoding', 'Origin'], 'etag': ['"abc"']},
                         json.loads(self.record['http_headers_str']))

    def test_body_and_metadata_stay_available_for_later_analysis(self):
        # The ETag checks read both after parsing.
        self.assertEqual(b'body', self.item.data)
        self.assertEqual('"abc"', self.item.metadata.get_attribute('etag')[0])

    def test_response_time_follows_the_run_timezone(self):
        tz = datetime.timezone(datetime.timedelta(hours=-5))
        item = chrome_cache_item(ISOLATED_KEY, FakeMetadata(HEADERS), timezone=tz)
        self.assertEqual(datetime.timedelta(hours=-5), item.response_time.utcoffset())

    def test_an_older_key_has_no_isolation_fields(self):
        old_key = types.SimpleNamespace(raw_key='https://a.example/', url='https://a.example/')
        record = jsonl(chrome_cache_item(old_key, FakeMetadata(HEADERS)))
        self.assertEqual('https://a.example/', record['cache_key'])
        self.assertNotIn('isolation_key_top_frame_site', record)

    def test_an_unrecorded_response_time_is_left_out(self):
        # ccl decodes a zero time as the Windows epoch.
        metadata = FakeMetadata(HEADERS)
        metadata.response_time = datetime.datetime(1601, 1, 1)
        item = chrome_cache_item(ISOLATED_KEY, metadata)
        self.assertIsNone(item.response_time)
        self.assertNotIn('response_time', jsonl(item))

    def test_no_certificates_leaves_the_field_out(self):
        record = jsonl(chrome_cache_item(ISOLATED_KEY, FakeMetadata(HEADERS, certs=[])))
        self.assertNotIn('cert_sha256', record)


class TestFormatHttpHeaders(unittest.TestCase):

    def test_not_recovered_is_blank(self):
        self.assertEqual('', utils.format_http_headers(None))

    def test_recovered_with_no_headers_is_an_empty_object(self):
        self.assertEqual('{}', utils.format_http_headers([]))

    def test_every_value_is_kept_in_order(self):
        self.assertEqual({'set-cookie': ['a=1', 'b=2'], 'date': ['x']},
                         json.loads(utils.format_http_headers(
                             [('set-cookie', 'a=1'), ('date', 'x'), ('set-cookie', 'b=2')])))

    def test_non_ascii_is_written_as_is(self):
        self.assertIn('café', utils.format_http_headers([('x-name', 'café')]))


class TestPrivateAttributesAreNotWritten(unittest.TestCase):

    def test_an_underscore_attribute_stays_out_of_jsonl(self):
        item = WebBrowser.CacheItem('p', 'https://a/', None, None, '', 'https://a/',
                                    metadata=object(), data=b'\x00\xff')
        item.row_type = 'cache'
        record = jsonl(item)
        self.assertEqual('https://a/', record['cache_key'])
        self.assertFalse([k for k in record if k.startswith('_')])


class TestFirefoxCache2Record(unittest.TestCase):

    def test_status_and_headers_are_set(self):
        ff = Firefox(FIREFOX_FIXTURE, no_copy=True, temp_dir=None, timezone=UTC)
        ff.parsed_artifacts = []
        ff.get_cache(os.path.join(FIREFOX_FIXTURE, 'cache2', 'entries'))
        item = next(i for i in ff.parsed_artifacts
                    if i.url == 'https://en.wikipedia.org/wiki/Computer_forensics')
        self.assertEqual('HTTP/2 200 OK', item.http_status)
        self.assertIn(item.url, item.cache_key)
        self.assertEqual(['"fixture-etag"'], json.loads(item.http_headers_str)['etag'])

    def test_a_repeated_header_keeps_both_values(self):
        _, headers, pairs = Firefox._split_response_head(
            'HTTP/1.1 200 OK\r\nVary: Accept-Encoding\r\nVary: Origin\r\n')
        self.assertEqual('Origin', headers['vary'])
        self.assertEqual([('vary', 'Accept-Encoding'), ('vary', 'Origin')], pairs)

    def test_no_response_head_is_unrecovered_not_empty(self):
        # Unrecovered renders '', a recovered head with no headers '{}'.
        self.assertIsNone(Firefox._split_response_head('')[2])
        self.assertEqual('', utils.format_http_headers(Firefox._split_response_head('')[2]))
        _, _, pairs = Firefox._split_response_head('HTTP/1.1 204 No Content\r\n')
        self.assertEqual([], pairs)
        self.assertEqual('{}', utils.format_http_headers(pairs))


class _ResponseHeadersFailAfterOneRow:
    """Wraps a connection so reading response_headers fails after its first row, as
    a damaged page later in the table does."""

    def __init__(self, conn):
        self._conn = conn

    def cursor(self):
        conn = self._conn

        class Cursor:
            def __init__(self):
                self._cursor = conn.cursor()
                self._fail = False

            def execute(self, sql, *args):
                self._fail = 'response_headers' in sql
                self._cursor.execute(sql, *args)
                return self

            def __iter__(self):
                for index, row in enumerate(self._cursor):
                    if self._fail and index == 1:
                        raise sqlite3.DatabaseError('database disk image is malformed')
                    yield row

        return Cursor()

    def close(self):
        self._conn.close()


class TestFirefoxCacheApiHeaders(unittest.TestCase):
    """Entry 1 has two header rows, entry 2 none."""

    def cache_api_items(self, damaged):
        temp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, temp, ignore_errors=True)
        cache_dir = os.path.join(temp, 'storage', 'default', 'https+++example.com', 'cache')
        os.makedirs(cache_dir)
        db = sqlite3.connect(os.path.join(cache_dir, 'caches.sqlite'))
        db.executescript(
            'CREATE TABLE storage(cache_id INT, key BLOB);'
            'CREATE TABLE entries(id INT, cache_id INT, request_method TEXT, '
            'request_url_no_query TEXT, request_url_query TEXT, request_referrer TEXT, '
            'response_status INT, response_status_text TEXT, response_body_id TEXT, '
            'response_body_disk_size INT);'
            'CREATE TABLE response_headers(entry_id INT, name TEXT, value TEXT);')
        db.execute("INSERT INTO storage VALUES (1, ?)", ('static'.encode('utf-16-le'),))
        db.execute("INSERT INTO entries VALUES (1, 1, 'GET', 'https://example.com/a', '', '', "
                   "200, 'OK', NULL, 0)")
        db.execute("INSERT INTO entries VALUES (2, 1, 'GET', 'https://example.com/b', '', '', "
                   "200, 'OK', NULL, 0)")
        db.execute("INSERT INTO response_headers VALUES (1, 'etag', '\"v1\"')")
        db.execute("INSERT INTO response_headers VALUES (1, 'content-type', 'text/css')")
        db.commit()
        db.close()

        browser = Firefox(temp, no_copy=True, temp_dir=None, timezone=UTC)
        browser.parsed_artifacts = []
        real_open = utils.open_sqlite_db

        def open_db(*args):
            conn = real_open(*args)
            return _ResponseHeadersFailAfterOneRow(conn) if damaged and conn else conn

        with mock.patch.object(utils, 'open_sqlite_db', side_effect=open_db):
            browser.get_cache_storage(temp)
        return {item.url: item for item in browser.parsed_artifacts}

    def test_a_fully_read_table_tells_none_from_some(self):
        items = self.cache_api_items(damaged=False)
        self.assertEqual({'etag': ['"v1"'], 'content-type': ['text/css']},
                         json.loads(items['https://example.com/a'].http_headers_str))
        self.assertEqual('{}', items['https://example.com/b'].http_headers_str)

    def test_rows_read_before_a_failure_are_kept(self):
        items = self.cache_api_items(damaged=True)
        a = items['https://example.com/a']
        self.assertEqual({'etag': ['"v1"']}, json.loads(a.http_headers_str))
        self.assertEqual('"v1"', a.etag)
        # The table was not read in full, so entry 2's headers are unread, not absent.
        self.assertEqual('', items['https://example.com/b'].http_headers_str)


if __name__ == '__main__':
    unittest.main()
