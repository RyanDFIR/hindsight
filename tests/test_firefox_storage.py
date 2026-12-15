import datetime
import os
import sqlite3
import struct
import tempfile
import unittest
from unittest import mock

from pyhindsight.browsers.firefox import Firefox


FIXTURE_DIR = os.path.join('tests', 'fixtures', 'firefox')


def _make_firefox():
    ff = Firefox(FIXTURE_DIR, no_copy=True, temp_dir=None,
                 timezone=datetime.timezone.utc)
    ff.parsed_artifacts = []
    ff.parsed_storage = []
    ff.preferences = []
    return ff


def _snappy_encode_raw(data):
    # Literal-only snappy raw block, mirrors make_fixtures.py.
    out = bytearray()
    n = len(data)
    while True:
        if n < 0x80:
            out.append(n)
            break
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    i = 0
    while i < len(data):
        chunk_len = min(60, len(data) - i)
        out.append((chunk_len - 1) << 2)
        out.extend(data[i:i + chunk_len])
        i += chunk_len
    return bytes(out)


class TestSnappyDecompressor(unittest.TestCase):

    def test_round_trip_short_literal(self):
        payload = b'Hello, Firefox!'
        encoded = _snappy_encode_raw(payload)
        self.assertEqual(Firefox._snappy_decompress(encoded), payload)

    def test_round_trip_multichunk_literal(self):
        payload = b'A' * 200 + b'B' * 200
        encoded = _snappy_encode_raw(payload)
        self.assertEqual(Firefox._snappy_decompress(encoded), payload)

    def test_handles_back_references(self):
        # Literal "ABCDEFGH" then a 2-byte-offset copy of length 8 at offset 8.
        encoded = bytes([
            16,
            0x1C,
        ]) + b'ABCDEFGH' + bytes([
            (7 << 2) | 0x02,
            0x08, 0x00,
        ])
        self.assertEqual(Firefox._snappy_decompress(encoded),
                         b'ABCDEFGHABCDEFGH')


class TestMozLz4Decoder(unittest.TestCase):

    def test_decompresses_pure_literal_block(self):
        # LZ4 token 0x50: 5 literal bytes, 0 match bytes.
        payload = b'\x50hello'
        framed = b'mozLz40\x00' + struct.pack('<I', 5) + payload
        tmp = os.path.join(FIXTURE_DIR, '_tmp_mozlz4_test.bin')
        with open(tmp, 'wb') as f:
            f.write(framed)
        try:
            result = Firefox._decompress_jsonlz4(tmp)
            self.assertEqual(result, b'hello')
        finally:
            os.remove(tmp)

    def test_rejects_wrong_magic(self):
        tmp = os.path.join(FIXTURE_DIR, '_tmp_mozlz4_bad.bin')
        with open(tmp, 'wb') as f:
            f.write(b'NOTAMOZ\x00' + struct.pack('<I', 0))
        try:
            self.assertIsNone(Firefox._decompress_jsonlz4(tmp))
        finally:
            os.remove(tmp)

    # Token 0x1F: one literal byte, then a match whose length carries on in the bytes
    # after the offset. Each 0xFF there adds 255 bytes of output.
    @staticmethod
    def _run_of_a(extra_length_bytes):
        return b'\x1FA' + struct.pack('<H', 1) + extra_length_bytes

    def _decompress_file(self, content):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'recovery.jsonlz4')
            with open(path, 'wb') as f:
                f.write(content)
            with mock.patch('pyhindsight.browsers.firefox.log') as log:
                result = Firefox._decompress_jsonlz4(path)
            self.warnings = [call.args[0] for call in log.warning.call_args_list]
            return result

    def test_a_match_that_fills_the_declared_size_exactly_is_decoded(self):
        # 1 literal + a match of 4 + 15 + 0 bytes.
        self.assertEqual(b'A' * 20, Firefox._lz4_block_decompress(self._run_of_a(b'\x00'), 20))

    def test_a_block_that_decodes_past_its_declared_size_is_refused(self):
        # 1,005 bytes of input standing for 255,020 bytes of output.
        bomb = self._run_of_a(b'\xFF' * 1000 + b'\x00')
        with self.assertRaises(ValueError):
            Firefox._lz4_block_decompress(bomb, 100)
        self.assertEqual(b'A' * 255020, Firefox._lz4_block_decompress(bomb, 255020))

    def test_literals_past_the_declared_size_are_refused(self):
        with self.assertRaises(ValueError):
            Firefox._lz4_block_decompress(b'\x50hello', 4)

    def test_a_file_that_decodes_past_its_declared_size_is_reported_and_skipped(self):
        bomb = self._run_of_a(b'\xFF' * 1000 + b'\x00')
        self.assertIsNone(self._decompress_file(b'mozLz40\x00' + struct.pack('<I', 100) + bomb))
        self.assertEqual(1, len(self.warnings))
        self.assertIn('more than its declared size', self.warnings[0])

    def test_a_file_declaring_more_than_the_most_accepted_is_reported_and_skipped(self):
        too_big = Firefox._MOZLZ4_MAX_SIZE + 1
        self.assertIsNone(self._decompress_file(b'mozLz40\x00' + struct.pack('<I', too_big) + b'\x50hello'))
        self.assertEqual(1, len(self.warnings))
        self.assertIn('not decompressed', self.warnings[0])


class TestStructuredCloneReader(unittest.TestCase):

    @staticmethod
    def _pair(tag, data):
        # 64-bit LE: high 32 bits = tag, low 32 = data.
        return struct.pack('<Q', (tag << 32) | data)

    def test_int32_value(self):
        buf = (
            self._pair(Firefox._SC_HEADER, 8) +
            self._pair(Firefox._SC_INT32, 42)
        )
        reader = Firefox._StructuredCloneReader(Firefox, buf)
        self.assertEqual(reader.read(), 42)

    def test_negative_int32(self):
        # 0xFFFFFFFF as signed int32 = -1.
        buf = (
            self._pair(Firefox._SC_HEADER, 8) +
            self._pair(Firefox._SC_INT32, 0xFFFFFFFF)
        )
        reader = Firefox._StructuredCloneReader(Firefox, buf)
        self.assertEqual(reader.read(), -1)

    def test_boolean_and_null(self):
        for sctag, data, expected in [
                (Firefox._SC_BOOLEAN, 1, True),
                (Firefox._SC_BOOLEAN, 0, False),
                (Firefox._SC_NULL, 0, None),
        ]:
            buf = self._pair(Firefox._SC_HEADER, 8) + self._pair(sctag, data)
            reader = Firefox._StructuredCloneReader(Firefox, buf)
            self.assertEqual(reader.read(), expected)

    def test_latin1_string(self):
        s = b'hello'
        data = 0x80000000 | len(s)
        body = s + b'\x00' * (8 - len(s))
        buf = (
            self._pair(Firefox._SC_HEADER, 8) +
            self._pair(Firefox._SC_STRING, data) +
            body
        )
        reader = Firefox._StructuredCloneReader(Firefox, buf)
        self.assertEqual(reader.read(), 'hello')

    def test_utf16_string(self):
        body = 'café'.encode('utf-16-le')
        data = len('café')
        padded = body + b'\x00' * (8 - len(body) % 8 if len(body) % 8 else 0)
        buf = (
            self._pair(Firefox._SC_HEADER, 8) +
            self._pair(Firefox._SC_STRING, data) +
            padded
        )
        reader = Firefox._StructuredCloneReader(Firefox, buf)
        self.assertEqual(reader.read(), 'café')

    def test_object_with_string_value(self):
        # {key: "v"} -> OBJECT_OBJECT, STRING("key"), STRING("v"), END_OF_KEYS.
        key_data = 0x80000000 | 3
        val_data = 0x80000000 | 1
        buf = (
            self._pair(Firefox._SC_HEADER, 8) +
            self._pair(Firefox._SC_OBJECT_OBJECT, 0) +
            self._pair(Firefox._SC_STRING, key_data) + b'key\x00\x00\x00\x00\x00' +
            self._pair(Firefox._SC_STRING, val_data) + b'v\x00\x00\x00\x00\x00\x00\x00' +
            self._pair(Firefox._SC_END_OF_KEYS, 0)
        )
        reader = Firefox._StructuredCloneReader(Firefox, buf)
        self.assertEqual(reader.read(), {'key': 'v'})

    def test_double(self):
        # Doubles are the raw 64-bit IEEE bit pattern; tag < SCTAG_HEADER.
        bits = struct.unpack('<Q', struct.pack('<d', 3.14))[0]
        buf = (
            self._pair(Firefox._SC_HEADER, 8) +
            struct.pack('<Q', bits)
        )
        reader = Firefox._StructuredCloneReader(Firefox, buf)
        self.assertAlmostEqual(reader.read(), 3.14)


class TestIDBKeyDecoder(unittest.TestCase):

    def test_string_key_with_byte_shift(self):
        # Type 0x30 = string; each char is stored as byte + 1.
        encoded = bytes([0x30]) + bytes(c + 1 for c in b'hello') + b'\x00'
        self.assertEqual(Firefox._decode_idb_key(encoded), 'hello')

    @staticmethod
    def _encode_string_key(text):
        # Key::EncodeAsString in Gecko's dom/indexedDB/Key.cpp, one UTF-16 code unit at a time.
        out = bytearray([0x30])
        units = text.encode('utf-16-le', 'surrogatepass')
        for i in range(0, len(units), 2):
            val = int.from_bytes(units[i:i + 2], 'little')
            if val <= 0x7E:
                out.append(val + 1)
            elif val <= 0x3FFF + 0x7F:
                out += (val - 0x7F + 0x8000).to_bytes(2, 'big')
            else:
                out += ((val << 6) | 0xC00000).to_bytes(3, 'big')
        return bytes(out) + b'\x00'

    def test_string_key_with_two_and_three_byte_characters(self):
        # U+407E is the last character stored in two bytes and U+407F the first in three.
        for text in ('caf\u00e9', '\u407e\u407f', '\u4e2d\u6587', '\uffff',
                     'key \U0001F600'):
            with self.subTest(text=text):
                self.assertEqual(
                    Firefox._decode_idb_key(self._encode_string_key(text)), text)

    def test_string_key_with_unpaired_surrogate(self):
        encoded = self._encode_string_key('a\ud800b')
        self.assertEqual(Firefox._decode_idb_key(encoded), 'a\ufffdb')

    def test_empty_key(self):
        self.assertEqual(Firefox._decode_idb_key(b''), '')

    def test_float_key_roundtrip(self):
        import struct
        d = 42.5
        raw = bytearray(struct.pack('>d', d))
        raw[0] |= 0x80
        encoded = bytes([0x10]) + bytes(raw)
        result = Firefox._decode_idb_key(encoded)
        self.assertEqual(float(result), 42.5)


class TestLocalStorage(unittest.TestCase):
    def test_walk_fixture_storage_directory(self):
        ff = _make_firefox()
        reported = ff.get_local_storage(FIXTURE_DIR)

        # One origin, two key/value pairs (one raw, one snappy-compressed).
        # get_local_storage reports partial failures, so it returns a ParseResult;
        # the count is the first field.
        self.assertEqual(reported.count, 2)
        self.assertFalse(reported.is_partial)
        self.assertEqual(len(ff.parsed_storage), 2)

        by_key = {item.key: item for item in ff.parsed_storage}

        self.assertEqual(by_key['theme'].value, 'dark')
        self.assertEqual(by_key['theme'].origin, 'https://en.wikipedia.org')

        self.assertIn('recent_articles', by_key['app_state'].value)
        self.assertIn('Computer forensics', by_key['app_state'].value)

    def test_values_decode_to_their_utf16_length(self):
        # Gecko stores a value as UTF-8 (conversion_type=1) unless it is not well-formed
        # UTF-16, which it keeps as raw UTF-16-LE (conversion_type=0). utf16_length is the
        # value's length in UTF-16 code units, so a correct decode has exactly that many.
        text = 'caf\u00e9 \u2713 \U0001F600'
        utf8 = text.encode('utf-8')
        lone_surrogate = 'a\ud800b'.encode('utf-16-le', 'surrogatepass')
        rows = [
            ('narrow', 9, 1, 0, utf8),
            ('narrow_snappy', 9, 1, 1, _snappy_encode_raw(utf8)),
            ('wide', 3, 0, 0, lone_surrogate),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            ls_dir = os.path.join(tmp, 'storage', 'default', 'https+++example.com', 'ls')
            os.makedirs(ls_dir)
            conn = sqlite3.connect(os.path.join(ls_dir, 'data.sqlite'))
            conn.execute(
                'CREATE TABLE data (key TEXT PRIMARY KEY, utf16_length INTEGER NOT NULL, '
                'conversion_type INTEGER NOT NULL, compression_type INTEGER NOT NULL, '
                'last_access_time INTEGER NOT NULL, value BLOB NOT NULL)')
            conn.executemany('INSERT INTO data VALUES (?, ?, ?, ?, 0, ?)', rows)
            conn.commit()
            conn.close()

            ff = _make_firefox()
            with mock.patch('pyhindsight.browsers.firefox.log') as log:
                ff.get_local_storage(tmp)
            warnings = [call.args[0] for call in log.warning.call_args_list]

        by_key = {item.key: item.value for item in ff.parsed_storage}
        self.assertEqual(by_key['narrow'], text)
        self.assertEqual(by_key['narrow_snappy'], text)
        # The unpaired surrogate's raw bytes are kept as escapes, and the rest of the value too.
        self.assertEqual(by_key['wide'], 'a\\x00\\xd8b')
        # The UTF-8 values decode to exactly utf16_length code units.
        for key, utf16_length, _, _, _ in rows[:2]:
            self.assertEqual(len(by_key[key].encode('utf-16-le')) // 2, utf16_length, key)
        self.assertEqual(len(warnings), 1)
        self.assertIn('not valid utf-16-le', warnings[0])

    def test_decode_origin_folder(self):
        self.assertEqual(
            Firefox._decode_origin_folder('https+++en.wikipedia.org'),
            'https://en.wikipedia.org')
        self.assertEqual(
            Firefox._decode_origin_folder('http+++localhost+8080'),
            'http://localhost:8080')


class TestCacheStorage(unittest.TestCase):
    def test_reads_entries_when_response_body_disk_size_column_is_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = os.path.join(
                tmp, 'storage', 'default', 'https+++example.com', 'cache')
            os.makedirs(cache_dir)
            db_path = os.path.join(cache_dir, 'caches.sqlite')
            conn = sqlite3.connect(db_path)
            conn.execute(
                'CREATE TABLE storage (cache_id INTEGER, key BLOB)')
            conn.execute(
                'INSERT INTO storage VALUES (1, ?)',
                ('v1'.encode('utf-16-le'),))
            conn.execute(
                'CREATE TABLE response_headers ('
                'entry_id INTEGER, name TEXT, value TEXT)')
            conn.execute(
                "INSERT INTO response_headers VALUES (1, 'content-type', 'text/html')")
            conn.execute(
                'CREATE TABLE entries ('
                'id INTEGER PRIMARY KEY, cache_id INTEGER, '
                'request_method TEXT, request_url_no_query TEXT, '
                'request_url_query TEXT, request_referrer TEXT, '
                'response_status INTEGER, response_status_text TEXT, '
                'response_body_id TEXT)')
            conn.execute(
                "INSERT INTO entries VALUES ("
                "1, 1, 'GET', 'https://example.com/index.html', '', '', "
                "200, 'OK', '')")
            conn.commit()
            conn.close()

            ff = Firefox(tmp, no_copy=True, temp_dir=None,
                         timezone=datetime.timezone.utc)
            ff.parsed_artifacts = []
            ff.parsed_storage = []
            ff.preferences = []

            reported = ff.get_cache_storage(tmp)

        self.assertEqual(reported.count, 1)
        self.assertFalse(reported.is_partial)
        self.assertEqual(len(ff.parsed_artifacts), 1)
        item = ff.parsed_artifacts[0]
        self.assertEqual(item.url, 'https://example.com/index.html')
        self.assertEqual(item.row_type, 'cache (Cache API)')
        self.assertEqual(item.data_summary, 'text/html')


if __name__ == '__main__':
    unittest.main()
