import datetime
import enum
import io
import json
import re
import struct
import sys
import unittest

from pyhindsight.browsers.chrome import Chrome
from pyhindsight.browsers.firefox import Firefox
from pyhindsight.lib.ccl_chromium_reader.serialization_formats import (
    ccl_blink_value_deserializer as blink,
    ccl_v8_value_deserializer as v8,
)
from pyhindsight.utils import render_indexeddb_value, with_precision


def item(cls, value_obj):
    return cls.IndexedDBItem('profile', 'https://example.com', 'k', None, 1, 'Live', 'db',
                             'source', object_store='store', value_obj=value_obj)


def chrome_date(ms):
    """A JS Date as Chrome's V8 reader decodes it: version header, then 'D' and a double."""
    raw = b'\xff\x0f' + b'D' + struct.pack('<d', ms)
    return v8.Deserializer(io.BytesIO(raw), host_object_delegate=None).read()


def firefox_date(ms):
    """A JS Date as Firefox's structured clone reader decodes it."""
    raw = (struct.pack('<Q', Firefox._SC_HEADER << 32 | 8) +
           struct.pack('<Q', Firefox._SC_DATE_OBJECT << 32) + struct.pack('<d', ms))
    return Firefox._StructuredCloneReader(Firefox, raw).read()


class TestJavaScriptDates(unittest.TestCase):
    """A JS Date holds whole milliseconds. Written with isoformat() alone it got six
    fraction digits, or none on a whole second, and Firefox wrote "<Date: N ms>" (#427)."""

    def render(self, value):
        return json.loads(render_indexeddb_value({'when': value}))['when']

    def test_milliseconds_get_exactly_three_digits(self):
        for read in (chrome_date, firefox_date):
            with self.subTest(browser=read.__name__):
                self.assertEqual('2023-11-14T22:13:20.123', self.render(read(1700000000123)))

    def test_a_whole_second_still_gets_three_digits(self):
        for read in (chrome_date, firefox_date):
            with self.subTest(browser=read.__name__):
                self.assertEqual('2023-11-14T22:13:20.000', self.render(read(1700000000000)))

    def test_both_browsers_render_a_date_the_same(self):
        for ms in (0, 1700000000123, -86400001):
            with self.subTest(ms=ms):
                self.assertEqual(render_indexeddb_value([chrome_date(ms)]),
                                 render_indexeddb_value([firefox_date(ms)]))

    def test_an_invalid_firefox_date_keeps_its_number(self):
        # new Date(NaN), and a Date past year 9999, have no Python datetime.
        self.assertEqual('<Date: nan ms>', firefox_date(float('nan')))
        self.assertEqual('<Date: 8640000000000000.0 ms>', firefox_date(8.64e15))

    def test_the_earliest_date_python_holds_still_gets_three_digits(self):
        # new Date(-62135596800000) is datetime.min, which with_precision leaves unmarked.
        self.assertEqual('0001-01-01T00:00:00.000', self.render(firefox_date(-62135596800000)))

    def test_a_firefox_map_keeps_a_date_key_apart_from_a_string_key(self):
        # new Map([[new Date(0), 'date'], ['1970-01-01 00:00:00', 'string']]): the Date key
        # used to become str(datetime), which is that string, and one entry was lost.
        def string(text):
            body = text.encode('latin-1')
            return (struct.pack('<Q', Firefox._SC_STRING << 32 | 0x80000000 | len(body)) +
                    body + b'\x00' * (-len(body) % 8))
        raw = (struct.pack('<Q', Firefox._SC_HEADER << 32 | 8) +
               struct.pack('<Q', Firefox._SC_MAP_OBJECT << 32) +
               struct.pack('<Q', Firefox._SC_DATE_OBJECT << 32) + struct.pack('<d', 0) +
               string('date') +
               string('1970-01-01 00:00:00') + string('string') +
               struct.pack('<Q', Firefox._SC_END_OF_KEYS << 32))
        value = Firefox._StructuredCloneReader(Firefox, raw).read()
        self.assertEqual({'1970-01-01T00:00:00.000': 'date', '1970-01-01 00:00:00': 'string'},
                         json.loads(render_indexeddb_value(value)))

    @staticmethod
    def firefox_map(*encoded):
        """A JS Map as Firefox's structured clone reader decodes it, from the bytes of
        its keys and values in order."""
        raw = (struct.pack('<Q', Firefox._SC_HEADER << 32 | 8) +
               struct.pack('<Q', Firefox._SC_MAP_OBJECT << 32) + b''.join(encoded) +
               struct.pack('<Q', Firefox._SC_END_OF_KEYS << 32))
        return Firefox._StructuredCloneReader(Firefox, raw).read()

    @staticmethod
    def sc_string(text):
        body = text.encode('latin-1')
        return (struct.pack('<Q', Firefox._SC_STRING << 32 | 0x80000000 | len(body)) +
                body + b'\x00' * (-len(body) % 8))

    @staticmethod
    def sc_int(number):
        return struct.pack('<Q', Firefox._SC_INT32 << 32 | (number & 0xFFFFFFFF))

    def test_a_firefox_map_keeps_a_number_key_apart_from_a_string_key(self):
        # new Map([[1, 'number'], ['1', 'string']]): the number key used to become '1',
        # so the second entry replaced the first before it reached the renderer (#444).
        value = self.firefox_map(self.sc_int(1), self.sc_string('number'),
                                 self.sc_string('1'), self.sc_string('string'))
        self.assertEqual({'<map entries>': [[1, 'number'], ['1', 'string']]},
                         json.loads(render_indexeddb_value(value)))

    def test_a_firefox_map_keeps_a_null_key_apart_from_the_string_none(self):
        # new Map([[null, 'a'], ['None', 'b']]): str(None) is 'None', so one entry was lost.
        value = self.firefox_map(struct.pack('<Q', Firefox._SC_NULL << 32), self.sc_string('a'),
                                 self.sc_string('None'), self.sc_string('b'))
        self.assertEqual({'null': 'a', 'None': 'b'}, json.loads(render_indexeddb_value(value)))

    def test_a_firefox_map_keeps_a_null_key_apart_from_the_string_null(self):
        # Typed keys that still collide once rendered are written as pairs (#426).
        value = self.firefox_map(struct.pack('<Q', Firefox._SC_NULL << 32), self.sc_string('a'),
                                 self.sc_string('null'), self.sc_string('b'))
        self.assertEqual({'<map entries>': [[None, 'a'], ['null', 'b']]},
                         json.loads(render_indexeddb_value(value)))

    def test_a_firefox_map_still_renders_as_an_object_when_keys_do_not_collide(self):
        value = self.firefox_map(self.sc_int(1), self.sc_string('number'),
                                 self.sc_string('x'), self.sc_string('string'))
        self.assertEqual({'1': 'number', 'x': 'string'}, json.loads(render_indexeddb_value(value)))

    def test_a_firefox_map_with_an_object_key_keeps_the_entry(self):
        # new Map([[{}, 'object']]): a dict can't be a dict key, so it falls back to its text.
        empty_object = (struct.pack('<Q', Firefox._SC_OBJECT_OBJECT << 32) +
                        struct.pack('<Q', Firefox._SC_END_OF_KEYS << 32))
        value = self.firefox_map(empty_object, self.sc_string('object'))
        self.assertEqual({'{}': 'object'}, json.loads(render_indexeddb_value(value)))

    def test_a_firefox_map_with_an_array_key_keeps_the_entry(self):
        empty_array = (struct.pack('<Q', Firefox._SC_ARRAY_OBJECT << 32) +
                       struct.pack('<Q', Firefox._SC_END_OF_KEYS << 32))
        value = self.firefox_map(empty_array, self.sc_string('array'))
        self.assertEqual({'[]': 'array'}, json.loads(render_indexeddb_value(value)))

    def test_a_datetime_already_marked_keeps_its_precision(self):
        dt = with_precision(datetime.datetime(2023, 1, 2, 3, 4, 5), 's')
        self.assertEqual('2023-01-02T03:04:05', self.render(dt))


class TestBothBrowsersRenderTheSameJson(unittest.TestCase):
    """Chrome wrote an IndexedDB value as Python's repr, Firefox as JSON cut at 2,000
    characters, so the same column could not be read the same way across browsers (#328).
    """

    VALUE = {'name': 'Ada', 'tags': ['a', 'b'], 'n': 3, 'ok': True, 'none': None}

    def test_chrome_and_firefox_render_one_value_identically(self):
        self.assertEqual(item(Chrome, self.VALUE).value, item(Firefox, self.VALUE).value)

    def test_the_rendering_is_json(self):
        self.assertEqual(self.VALUE, json.loads(item(Chrome, self.VALUE).value))

    def test_a_string_value_is_a_json_string(self):
        # Quoted, so a stored "null" or "3" is not mistaken for a null or a number.
        self.assertEqual('"null"', item(Chrome, 'null').value)

    def test_non_ascii_is_written_as_is(self):
        self.assertEqual('"café ☕"', item(Firefox, 'café ☕').value)

    def test_a_long_value_is_not_truncated(self):
        # Firefox cut at 2,000 characters. The XLSX writer still cuts cells at Excel's
        # 32,767 and marks the cut; SQLite and JSONL keep everything.
        big = 'x' * 100_000
        for cls in (Chrome, Firefox):
            with self.subTest(browser=cls.__name__):
                self.assertEqual(big, json.loads(item(cls, big).value))

    def test_no_value_and_null_still_render_blank(self):
        for cls in (Chrome, Firefox):
            with self.subTest(browser=cls.__name__):
                self.assertEqual('', item(cls, None).value)
                self.assertEqual('', cls.IndexedDBItem(
                    'p', 'o', 'k', None, 1, 'Live', 'db', 's').value)

    def test_a_pre_rendered_string_is_kept_as_given(self):
        failed = Firefox.IndexedDBItem('p', 'o', 'k', '<decode failed: x>', 1, 'Live',
                                       'db', 's')
        self.assertEqual('<decode failed: x>', failed.value)


class TestTypesJsonCannotHold(unittest.TestCase):

    def render(self, value):
        rendered = render_indexeddb_value(value)
        return json.loads(rendered)

    def test_bytes_are_hex(self):
        self.assertEqual('00016162', self.render(b'\x00\x01ab'))
        self.assertEqual({'buf': 'ff'}, self.render({'buf': bytearray(b'\xff')}))

    def test_a_set_is_a_sorted_list(self):
        self.assertEqual(['a', 'b', 'c'], self.render({'c', 'a', 'b'}))

    def test_a_set_renders_the_same_every_time(self):
        mixed = {3, 'a', 1.5, None}
        self.assertEqual(render_indexeddb_value(mixed),
                         render_indexeddb_value(set(reversed(list(mixed)))))

    def test_a_datetime_is_iso_8601(self):
        # V8 dates come back naive, holding UTC. See TestJavaScriptDates for the digits.
        self.assertEqual('2023-01-02T03:04:05.000',
                         self.render(datetime.datetime(2023, 1, 2, 3, 4, 5)))

    def test_nan_and_infinities_use_their_javascript_names(self):
        # Strict JSON has no number for them; json.dumps would write a bare NaN token.
        self.assertEqual(['NaN', 'Infinity', '-Infinity', 1.5],
                         self.render([float('nan'), float('inf'), float('-inf'), 1.5]))

    def test_undefined_is_a_marker_distinct_from_null(self):
        self.assertEqual({'a': '<Undefined>', 'b': None},
                         self.render({'a': v8._Undefined(), 'b': None}))

    def test_a_crypto_key_is_an_object_of_its_fields(self):
        key = blink.CryptoKey(
            sub_type=blink.V8CryptoKeySubType.AesKey,
            algorithm_type=blink.V8CryptoKeyAlgorithm.AesGcmTag,
            hash_type=None, asymmetric_key_type=None, byte_length=16,
            public_exponent=None, named_curve_type=None,
            key_usage=blink.V8CryptoKeyUsage.kEncryptUsage | blink.V8CryptoKeyUsage.kDecryptUsage,
            key_data=b'\x01\x02')
        rendered = self.render({'key': key})['key']
        self.assertEqual('AesKey', rendered['sub_type'])
        self.assertEqual('AesGcmTag', rendered['algorithm_type'])
        self.assertIsNone(rendered['hash_type'])
        self.assertEqual(16, rendered['byte_length'])
        self.assertEqual('0102', rendered['key_data'])
        self.assertEqual({'kEncryptUsage', 'kDecryptUsage'},
                         set(rendered['key_usage'].split('|')))

    def test_a_regular_expression(self):
        self.assertEqual('/ab+c/', self.render(re.compile('ab+c')))

    def test_a_typed_array_tuple_is_a_list(self):
        self.assertEqual([1, 2, 3], self.render((1, 2, 3)))

    def test_non_string_keys_become_strings(self):
        self.assertEqual({'1': 'a', '2.5': 'b', 'null': 'c'},
                         self.render({1: 'a', 2.5: 'b', None: 'c'}))
        self.assertEqual({'false': 'a'}, self.render({False: 'a'}))
        self.assertEqual({'00ff': 'a'}, self.render({b'\x00\xff': 'a'}))

    def test_keys_that_collide_as_strings_keep_every_entry(self):
        # A JS Map can hold both 1 and "1"; as object names they would be one key, and
        # the object would silently keep only the later entry.
        self.assertEqual({'<map entries>': [[1, 'number'], ['1', 'string']]},
                         self.render({1: 'number', '1': 'string'}))
        self.assertEqual({'<map entries>': [[None, 'a'], ['null', 'b']]},
                         self.render({None: 'a', 'null': 'b'}))

    def test_a_str_backed_enum_renders_by_name(self):
        class Colour(str, enum.Enum):
            RED = 'r'
        self.assertEqual({'c': 'RED'}, self.render({'c': Colour.RED}))

    def test_deep_nesting_renders(self):
        deep = 'leaf'
        for _ in range(300):
            deep = {'d': [deep]}
        self.assertEqual(json.loads(json.dumps(deep)), self.render(deep))

    def test_nesting_past_the_recursion_limit_does_not_raise(self):
        # Raising here would abort the whole SQLite or JSONL export, not one record.
        deep = []
        for _ in range(sys.getrecursionlimit() * 2):
            deep = [deep]
        with self.assertLogs('pyhindsight.utils', 'WARNING'):
            self.assertEqual('"<too deeply nested to render>"', item(Chrome, deep).value)

    def test_big_integers_are_exact(self):
        # A JS BigInt can exceed any float.
        self.assertEqual('123456789012345678901234567890',
                         render_indexeddb_value(123456789012345678901234567890))

    def test_a_cyclic_value_renders(self):
        # V8 and Firefox's structured clone keep back-references, so a value can contain
        # itself. json.dumps raises on that.
        node = {'name': 'root'}
        node['self'] = node
        self.assertEqual({'name': 'root', 'self': '<circular reference>'}, self.render(node))

    def test_a_shared_reference_without_a_cycle_renders_in_full(self):
        shared = {'x': 1}
        self.assertEqual({'a': {'x': 1}, 'b': {'x': 1}},
                         self.render({'a': shared, 'b': shared}))

    def test_another_object_renders_as_its_string(self):
        self.assertEqual('<SharedObject; id: 7>', self.render(v8.SharedObject(7)))

    def test_the_output_is_one_line(self):
        self.assertNotIn('\n', render_indexeddb_value({'a': 'line\nbreak', 'b': [1, 2]}))


if __name__ == '__main__':
    unittest.main()
