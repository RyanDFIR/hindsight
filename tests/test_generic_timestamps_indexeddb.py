import json
import unittest
from types import SimpleNamespace
from unittest import mock

from pyhindsight import utils
from pyhindsight.browsers.webbrowser import WebBrowser
from pyhindsight.plugins import generic_timestamps
from pyhindsight.plugins.generic_timestamps import find_time_field

MILLISECONDS = 1619905544905
FRIENDLY = '2021-05-01 21:45:44.905 [potential timestamp]'
OTHER = 1500000000123


def item(**kwargs):
    kwargs.setdefault('value', None)
    return WebBrowser.IndexedDBItem(
        profile='p', origin='https://example.test/', key='k', seq=1, state='Live', database='db',
        source_path='s', **kwargs)


def local_storage(value):
    return WebBrowser.LocalStorageItem(
        profile='p', origin='https://example.test/', key='k', value=value, seq=1, state='Live', source_path='s')


def interpret(*items):
    for i in items:
        i.interpretation = None
    generic_timestamps.plugin(SimpleNamespace(parsed_artifacts=[], parsed_storage=list(items)))
    return [i.interpretation for i in items]


class TestStorageTimestamps(unittest.TestCase):
    def test_a_number_stored_as_text(self):
        # It renders as "1619905544905", quotes included.
        self.assertEqual([FRIENDLY], interpret(item(value_obj=str(MILLISECONDS))))

    def test_a_number(self):
        self.assertEqual([FRIENDLY], interpret(item(value_obj=MILLISECONDS)))

    def test_a_whole_number_stored_as_a_double(self):
        # How JavaScript's Date.now() is stored. It renders as 1619905544905.0.
        self.assertEqual([FRIENDLY], interpret(item(value_obj=float(MILLISECONDS))))

    def test_other_doubles_are_left_alone(self):
        self.assertEqual([None] * 5, interpret(*(item(value_obj=n) for n in (
            5.0, 2147483648.0, 1e300, float('nan'), float('inf')))))

    def test_a_value_the_parser_gave_as_text(self):
        self.assertEqual([FRIENDLY, FRIENDLY, None], interpret(
            item(value=str(MILLISECONDS)), item(value=f'timestamp: {MILLISECONDS}'), item(value='x')))

    def test_a_named_time_inside_a_value(self):
        self.assertEqual([FRIENDLY] * 3, interpret(
            item(value_obj={'a': [{'lastUpdated': MILLISECONDS}]}),
            item(value_obj=json.dumps({'lastUpdated': MILLISECONDS})),
            local_storage(json.dumps({'a': json.dumps({'lastUpdated': MILLISECONDS})}))))

    def test_local_storage_text_that_is_not_json(self):
        self.assertEqual([FRIENDLY, FRIENDLY, None, None], interpret(
            local_storage(str(MILLISECONDS)), local_storage(f'timestamp={MILLISECONDS}'),
            local_storage(f'created={MILLISECONDS}'), local_storage('{not json')))

    def test_other_values_are_left_alone(self):
        self.assertEqual([None] * 6, interpret(
            item(), item(value_obj=None), item(value_obj={'id': MILLISECONDS}), item(value_obj='timestamp'),
            item(value_obj=f'x{MILLISECONDS}'), item(value_obj=True)))

    def test_values_are_not_rendered_to_be_searched(self):
        with mock.patch.object(utils, 'render_indexeddb_value', side_effect=AssertionError):
            self.assertEqual([FRIENDLY, None], interpret(
                item(value_obj={'timestamp': MILLISECONDS}), item(value_obj={'a': [1, 2]})))


class TestFindTimeField(unittest.TestCase):
    def test_names_that_say_time(self):
        for name in ('timestamp', 'timeStamp', 'lastAccessedTimestamp', 'Start timestamp', 'TIMESTAMP', 'time',
                     'requestTimeMs', 'lastUseMs', 'created', 'createdAt', 'created_at', 'last-update-date',
                     'lastModified', 'lastVisit', 'firstVisit', 'last-update', 'lastFetched', 'HTTPDate',
                     'sessionTS', 'ts', 'ctime', 'expires', 'expireTimestampMs'):
            with self.subTest(name=name):
                self.assertEqual(str(MILLISECONDS), find_time_field({name: MILLISECONDS}))

    def test_names_that_do_not(self):
        for name in ('id', 'v', 'T', 'nrt-e', 'value', 'count', 'update', 'candidate', 'sometimes', 'format',
                     'visit',
                     'lastMessageId', 'items', ''):
            with self.subTest(name=name):
                self.assertIsNone(find_time_field({name: MILLISECONDS}))

    def test_short_names_come_after_the_clearer_ones(self):
        for name in ('t', 'e'):
            with self.subTest(name=name):
                self.assertEqual(str(MILLISECONDS), find_time_field({name: MILLISECONDS}))
                self.assertEqual(str(OTHER), find_time_field({name: MILLISECONDS, 'deep': {'expires': OTHER}}))
                for value in (5, 123, 10 ** 21, 'click'):
                    self.assertIsNone(find_time_field({name: value}))

    def test_values_that_could_be_times(self):
        for value, digits in ((1619905544, '1619905544'), (1619905544905, '1619905544905'),
                              (1619905544905000, '1619905544905000'), (13264379144905000, '13264379144905000'),
                              ('1619905544905', '1619905544905'), ('0001619905544905', '1619905544905'),
                              (1619905544905.23, '1619905544905.23'), (1619905544.5, '1619905544.5')):
            with self.subTest(value=value):
                self.assertEqual(digits, find_time_field({'time': value}))

    def test_values_that_could_not(self):
        for value in (0, -1, 5, 16199055449, 9619905544, '', 'now', None, True, [1], float('nan'), float('inf'),
                      1e300, 10 ** 5000, '9' * 5000, '2021-05-01'):
            with self.subTest(kind=type(value).__name__):
                self.assertIsNone(find_time_field({'time': value}))

    def test_a_fraction_is_kept(self):
        for value, expected in ((1619905544905.25, '2021-05-01 21:45:44.90525'),
                                (1619905544.5, '2021-05-01 21:45:44.5')):
            with self.subTest(value=value):
                self.assertEqual([f'{expected} [potential timestamp]'] * 3, interpret(
                    item(value_obj=value), item(value_obj={'time': value}), local_storage(json.dumps({'time': value}))))

    def test_a_duration_is_not_a_time(self):
        two_weeks = 14 * 24 * 60 * 60 * 1000  # 2008-05-01, if it were seconds
        for name in ('maxAgeMs', 'expiry_ms', 'TTL_MS', 'timeToLiveMillis', 'cacheExpiryDuration', 'updateTimeInterval'):
            with self.subTest(name=name):
                self.assertIsNone(find_time_field({name: two_weeks}))
                self.assertIsNone(find_time_field({name: float(two_weeks) + 0.5}))
        self.assertEqual(str(MILLISECONDS), find_time_field({'maxAgeMs': two_weeks, 'lastUseMs': MILLISECONDS}))
        self.assertEqual(str(two_weeks), find_time_field({'created': two_weeks}))

    def test_json_after_white_space(self):
        self.assertEqual([None, FRIENDLY], interpret(
            local_storage(json.dumps({'timestamp': None, 'id': MILLISECONDS}).join((' \n', ''))),
            local_storage(' ' + json.dumps({'created': MILLISECONDS}))))

    def test_tuples_and_sets(self):
        for value in ([('meta', {'timestamp': MILLISECONDS})], {f'timestamp={MILLISECONDS}'},
                      frozenset((f'timestamp={MILLISECONDS}',)), {'a': {f'timestamp={MILLISECONDS}', 'b'}}):
            with self.subTest(value=value):
                self.assertEqual(str(MILLISECONDS), find_time_field(value))

    def test_a_number_too_long_for_text_in_a_set(self):
        # Python won't turn an int of over 4,300 digits into a string.
        huge = 10 ** 5000
        for value in ({huge, f'timestamp={MILLISECONDS}'}, {(huge, 1), f'timestamp={MILLISECONDS}'},
                      {('a', huge), f'timestamp={MILLISECONDS}'}):
            self.assertEqual(str(MILLISECONDS), find_time_field(value))

    def test_an_objects_own_field_comes_before_a_nested_one(self):
        self.assertEqual(str(MILLISECONDS), find_time_field(
            {'meta': {'timestamp': OTHER}, 'timestamp': MILLISECONDS}))

    def test_many_values_held_as_json_text(self):
        # Each is freed once it's read, so a later one can be given the same id.
        for count in range(1, 60):
            texts = [json.dumps({'n': n}) for n in range(count)] + [json.dumps({'created': MILLISECONDS})]
            self.assertEqual(str(MILLISECONDS), find_time_field(texts))

    def test_times_outside_the_window(self):
        # The last second before it, its first, its last, and the first after it.
        for seconds, plausible in ((1199145599, False), (1199145600, True), (2208988799, True), (2208988800, False)):
            with self.subTest(seconds=seconds):
                self.assertEqual(str(seconds) if plausible else None, find_time_field({'time': seconds}))
                self.assertEqual([plausible] * 2, [i is not None for i in interpret(
                    item(value_obj={'time': seconds}), local_storage(f'timestamp={seconds}'))])
        # One outside it doesn't hide one inside.
        self.assertEqual(str(MILLISECONDS), find_time_field({'timestamp': 1000000001, 'created': MILLISECONDS}))

    def test_only_the_fields_own_value_counts(self):
        # The text search would take the first long number after the word.
        self.assertIsNone(find_time_field({'timestamp': None, 'id': MILLISECONDS}))

    def test_a_timestamp_beats_other_times_and_an_expiry_comes_last(self):
        self.assertEqual(str(MILLISECONDS), find_time_field(
            {'expires': OTHER, 'created': OTHER, 'deep': {'timestamp': MILLISECONDS}}))
        self.assertEqual(str(MILLISECONDS), find_time_field(
            {'expirationTimestampMs': OTHER, 'deep': {'created': MILLISECONDS}}))

    def test_the_first_of_the_best_named_fields(self):
        self.assertEqual(str(MILLISECONDS), find_time_field(
            [{'created': MILLISECONDS}, {'updated': OTHER}]))

    def test_a_label_in_text_is_used_when_no_field_is(self):
        text = f'x timestamp={MILLISECONDS}'
        self.assertEqual(str(MILLISECONDS), find_time_field({'log': text}))
        self.assertEqual(str(OTHER), find_time_field({'log': text, 'deep': {'expires': OTHER}}))
        # One that is no time doesn't end the search.
        self.assertEqual(str(MILLISECONDS), find_time_field(['timestamp 99999999999', text]))

    def test_a_value_that_contains_itself(self):
        value = {'a': []}
        value['a'].append(value)
        self.assertIsNone(find_time_field(value))

    def test_a_deeply_nested_value(self):
        value = {'time': MILLISECONDS}
        for _ in range(100_000):
            value = [value]
        self.assertEqual(str(MILLISECONDS), find_time_field(value))
        while isinstance(value, list):  # take it apart here, not in nested deallocations
            value = value.pop()


if __name__ == '__main__':
    unittest.main()
