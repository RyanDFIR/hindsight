import io
import json
import unittest

from pyhindsight.browsers.chrome import Chrome
from pyhindsight.lib.ccl_chromium_reader.serialization_formats import ccl_v8_value_deserializer as v8

HEADER = b'\xff\x0f'  # V8 serializer version 15


def read(body):
    return v8.Deserializer(io.BytesIO(HEADER + body), host_object_delegate=None).read()


def rendered(body):
    """The IndexedDB Value column for a Chrome record holding this V8 value."""
    value = read(body)
    item = Chrome.IndexedDBItem('profile', 'https://example.com', 'k', None, 1, 'Live', 'db',
                                'source', object_store='store', value_obj=value)
    return json.loads(item.value)


def one_byte(raw):
    return b'"' + bytes([len(raw)]) + raw


def int32(n):
    zigzag = (n << 1) ^ (n >> 31)
    out = bytearray()
    while True:
        low, zigzag = zigzag & 0x7F, zigzag >> 7
        out.append(low | (0x80 if zigzag else 0))
        if not zigzag:
            return b'I' + bytes(out)


class TestOneByteStringsAreLatin1(unittest.TestCase):
    """V8 writes a string whose characters all fit in U+0000 to U+00FF as a one-byte
    (Latin-1) string. The bundled reader decoded it as ASCII and returned the bytes when
    that failed, and since #426 rendered bytes as hex, so "café" came out as "636166e9".
    Fixed upstream in ccl (issue #55) and bundled from the fork.
    """

    def test_a_latin1_string_is_text(self):
        self.assertEqual('café', read(one_byte(b'caf\xe9')))
        self.assertEqual('360° Video', rendered(one_byte('360° Video'.encode('latin-1'))))

    def test_an_ascii_string_is_unchanged(self):
        self.assertEqual('hello', read(one_byte(b'hello')))

    def test_property_names_and_values_are_text(self):
        body = (b'o' + one_byte(b'name') + one_byte(b'Jos\xe9') +
                one_byte(b'\xe9t\xe9') + int32(1) + b'{\x02')
        self.assertEqual({'name': 'José', 'été': 1}, rendered(body))

    def test_an_array_buffer_is_still_hex(self):
        # Binary data has its own tag, so it keeps the hex rendering.
        self.assertEqual('00e9ff', rendered(b'B\x03\x00\xe9\xff'))


class TestNegativeInt32(unittest.TestCase):
    """ZigZag decoding put every negative Int32 one step toward zero, so -1 was written as
    0. Fixed upstream in ccl (issue #54) and bundled from the fork.
    """

    def test_negative_numbers_keep_their_value(self):
        for n in (-1, -2, -3, -64, -65, -2 ** 31):
            with self.subTest(n=n):
                self.assertEqual(n, read(int32(n)))

    def test_positive_numbers_are_unchanged(self):
        for n in (0, 1, 2, 63, 64, 2 ** 31 - 1):
            with self.subTest(n=n):
                self.assertEqual(n, read(int32(n)))

    def test_minus_one_in_a_record_is_minus_one(self):
        self.assertEqual({'tabId': -1}, rendered(b'o' + one_byte(b'tabId') + int32(-1) + b'{\x01'))


if __name__ == '__main__':
    unittest.main()
