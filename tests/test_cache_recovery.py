import datetime
import json
import os
import struct
import tempfile
import unittest

from pyhindsight.analysis import HindsightEncoder
from pyhindsight.browsers.chrome import Chrome, cache_row_type
from pyhindsight.lib.ccl_chromium_reader.ccl_chromium_cache import slow_super_fast_hash

WHEN = datetime.datetime(2021, 5, 1, 21, 45, 44, tzinfo=datetime.timezone.utc)
CHROME_TIME = int((WHEN - datetime.datetime(1601, 1, 1, tzinfo=datetime.timezone.utc)).total_seconds()) * 1_000_000
LONG_URL = 'https://example.test/' + 'a' * 600


def address(block, count=1):
    """The address of blocks in data_1, which holds 256 byte blocks."""
    return 0x80000000 | (2 << 28) | ((count - 1) << 24) | (1 << 16) | block


class BlockfileCache:
    """Writes a small blockfile cache: an index, and everything else in data_1."""

    def __init__(self, folder):
        self.folder = folder
        self.blocks = {}
        self.buckets = []
        self.end = 0

    def put(self, data, at=None):
        at = self.end if at is None else at
        count = -(-len(data) // 256)
        for i in range(count):
            self.blocks[at + i] = data[i * 256:(i + 1) * 256].ljust(256, b'\0')
        self.end = max(self.end, at + count)
        return address(at, count)

    def entry(self, url, body=b'body', next_entry=0, live=True, body_address=None,
              empty_metadata=False):
        """Adds an entry and returns its address. One that isn't live is left out of the index."""
        headers = b'HTTP/1.1 200\0content-type: text/plain\0\0'
        host = b'192.0.2.1'
        metadata = struct.pack('<IQQI', 3, CHROME_TIME, CHROME_TIME, len(headers)) + headers
        metadata += b'\0' * (-len(metadata) % 4) + struct.pack('<I', len(host)) + host
        metadata += b'\0' * (-len(metadata) % 4) + struct.pack('<I', 443)
        metadata = struct.pack('<I', len(metadata)) + metadata
        metadata_address = self.put(metadata)
        if empty_metadata:
            metadata = b''
        if body_address is None:
            body_address = self.put(body)
        key = url.encode()
        record = struct.pack(
            '<IIIiiiQiI4i4II4i', slow_super_fast_hash(key), next_entry, 0, 0, 0, 0, CHROME_TIME, len(key), 0,
            len(metadata), len(body), 0, 0, metadata_address, body_address, 0, 0, 0, 0, 0, 0, 0)
        record += struct.pack('<I', slow_super_fast_hash(record))
        where = self.put(record + key)
        if live:
            self.buckets.append(where)
        return where

    def write(self):
        with open(os.path.join(self.folder, 'index'), 'wb') as f:
            f.write(struct.pack('<IIiIiIIiii', 0xC103CAC3, 0x20000, 0, 0, 0, 0, 0, 16, 0, 0).ljust(368, b'\0'))
            f.write(struct.pack('<16I', *self.buckets, *[0] * (16 - len(self.buckets))))
        with open(os.path.join(self.folder, 'data_1'), 'wb') as f:
            f.write(struct.pack('<IIhhiii', 0xC104CAC3, 0x20000, 1, 0, 256, 0, 0).ljust(8192, b'\0'))
            for i in range(self.end):
                f.write(self.blocks[i])


class TestCacheRecovery(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.profile = folder.name
        os.mkdir(os.path.join(self.profile, 'Cache'))
        self.cache = BlockfileCache(os.path.join(self.profile, 'Cache'))

    def rows(self, row_type='cache'):
        self.cache.write()
        chrome = Chrome(self.profile, timezone=datetime.timezone.utc, no_copy=True)
        chrome.get_cache(self.profile, 'Cache', row_type=row_type)
        return chrome.parsed_artifacts

    def test_an_entry_the_index_does_not_lead_to(self):
        self.cache.entry('https://example.test/live')
        self.cache.entry('https://example.test/gone', body=b'was here', live=False)
        live, gone = self.rows()
        self.assertEqual(('cache', 'https://example.test/live'), (live.row_type, live.url))
        self.assertEqual(('cache (recovered)', 'https://example.test/gone'), (gone.row_type, gone.url))
        self.assertEqual((b'was here', WHEN, 'HTTP/1.1 200'), (gone.data, gone.timestamp, gone.http_status))
        self.assertNotIn('reused', gone.locations)

    def test_the_jsonl_output_says_recovered(self):
        self.cache.entry('https://example.test/live')
        self.cache.entry('https://example.test/gone', live=False)
        states = [json.loads(json.dumps(row, cls=HindsightEncoder))['cached_state'] for row in self.rows()]
        self.assertEqual(['Cached', 'Recovered'], states)

    def test_a_cache_with_an_empty_index(self):
        self.cache.entry('https://example.test/gone', live=False)
        self.assertEqual(['cache (recovered)'], [row.row_type for row in self.rows()])

    def test_live_entries_are_not_recovered_as_well(self):
        # The second is reached through the first, and its key runs on into other blocks.
        second = self.cache.entry(LONG_URL, live=False)
        self.cache.entry('https://example.test/first', next_entry=second)
        self.assertEqual([('cache', 'https://example.test/first'), ('cache', LONG_URL)],
                         [(row.row_type, row.url) for row in self.rows()])

    def test_a_recovered_long_url(self):
        self.cache.entry(LONG_URL, live=False)
        self.assertEqual([LONG_URL], [row.url for row in self.rows()])

    def test_a_body_that_a_live_entry_reused(self):
        shared = self.cache.put(b'new body')
        self.cache.entry('https://example.test/live', body=b'new body', body_address=shared)
        self.cache.entry('https://example.test/gone', body=b'old body', body_address=shared, live=False)
        live, gone = self.rows()
        self.assertEqual(b'new body', live.data)
        self.assertIsNone(gone.data)
        self.assertIsNone(gone.body_sha256)
        self.assertIn('data: data_1 @ 8192 (since reused)', gone.locations)

    def test_headers_that_a_live_entry_reused(self):
        self.cache.entry('https://example.test/gone', live=False)
        self.cache.entry('https://example.test/live', body_address=address(0))
        live, gone = self.rows()
        self.assertIsNone(gone.metadata)
        self.assertIn('metadata: data_1 @ 8192 (since reused)', gone.locations)

    def test_empty_headers_are_not_called_reused(self):
        self.cache.entry('https://example.test/gone', live=False, empty_metadata=True)
        gone, = self.rows()
        self.assertIsNone(gone.metadata)
        self.assertIn('metadata: data_1 @ 8192', gone.locations)
        self.assertNotIn('reused', gone.locations)

    def test_the_same_url_live_and_recovered(self):
        self.cache.entry('https://example.test/', body=b'new')
        self.cache.entry('https://example.test/', body=b'old', live=False)
        self.assertEqual([('cache', b'new'), ('cache (recovered)', b'old')],
                         [(row.row_type, row.data) for row in self.rows()])
        for row in self.rows():
            self.assertEqual(('https://example.test/',) * 2, (row.url, row.cache_key))

    def test_a_key_that_was_overwritten(self):
        where = self.cache.entry(LONG_URL, live=False)
        self.cache.put(b'something else', (where & 0xffff) + 1)
        row, = self.rows()
        self.assertEqual(('cache (recovered)', '', None, b'body'), (row.row_type, row.url, row.cache_key, row.data))

    def test_a_damaged_data_file_the_live_entries_do_not_use(self):
        self.cache.entry('https://example.test/live')
        with open(os.path.join(self.profile, 'Cache', 'data_3'), 'wb') as f:
            f.write(b'\0' * 100)
        self.assertEqual(['cache'], [row.row_type for row in self.rows()])

    def test_row_types(self):
        for row_type, expected in (('cache', 'cache (recovered)'), ('cache (gpu)', 'cache (gpu, recovered)'),
                                   (None, 'cache (recovered)')):
            with self.subTest(row_type=row_type):
                self.assertEqual(expected, cache_row_type(row_type, True))
                self.assertEqual(row_type, cache_row_type(row_type, False))


# Computed with Chromium's third_party/superfasthash/superfasthash.c.
HASHES = {
    b'a': 291415938,
    b'ab': 1366002500,
    b'abc': 3535673738,
    b'abcd': 3671636187,
    b'abcde': 1374488366,
    b'https://example.test/': 1182732730,
    b'\xff': 0,
    b'ab\xff': 3261008212,
    b'abc\xe9z': 1069607039,
    b'abcdef\xc3': 1803109590,
}


class TestKeyHash(unittest.TestCase):
    def test_every_tail_length(self):
        for data, expected in HASHES.items():
            with self.subTest(data=data):
                self.assertEqual(expected, slow_super_fast_hash(data))


if __name__ == '__main__':
    unittest.main()
