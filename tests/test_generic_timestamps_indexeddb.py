import dataclasses
import datetime
import enum
import random
import re
import unittest
from types import SimpleNamespace
from unittest import mock

from pyhindsight import utils
from pyhindsight.browsers.webbrowser import WebBrowser
from pyhindsight.plugins import generic_timestamps

MILLISECONDS = 1619905544905
FRIENDLY = '2021-05-01 21:45:44.905 [potential timestamp]'


class Color(enum.Enum):
    timestamp = 1
    red = 2


@dataclasses.dataclass
class Labelled:
    timestamp: object


@dataclasses.dataclass
class Plain:
    size: object


def item(**kwargs):
    kwargs.setdefault('value', None)
    return WebBrowser.IndexedDBItem(
        profile='p', origin='https://example.test/', key='k', seq=1, state='Live', database='db',
        source_path='s', **kwargs)


def interpret(*items):
    for i in items:
        i.interpretation = None
    generic_timestamps.plugin(SimpleNamespace(parsed_artifacts=[], parsed_storage=list(items)))
    return [i.interpretation for i in items]


class TestIndexedDBTimestamps(unittest.TestCase):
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
            MILLISECONDS + 0.5, 5.0, 1e300, float('nan'), float('inf')))))

    def test_a_value_the_parser_gave_as_text(self):
        self.assertEqual([FRIENDLY, FRIENDLY, None], interpret(
            item(value=str(MILLISECONDS)), item(value=f'timestamp: {MILLISECONDS}'), item(value='x')))

    def test_a_labelled_time_inside_a_value(self):
        self.assertEqual([FRIENDLY, FRIENDLY, FRIENDLY], interpret(
            item(value_obj={'a': [{'timestamp': MILLISECONDS}]}),
            item(value_obj=f'{{"timestamp": {MILLISECONDS}}}'),
            item(value_obj=Labelled(MILLISECONDS))))

    def test_other_values_are_left_alone(self):
        self.assertEqual([None] * 6, interpret(
            item(), item(value_obj=None), item(value_obj={'time': MILLISECONDS}), item(value_obj='timestamp'),
            item(value_obj=f'x{MILLISECONDS}'), item(value_obj=True)))

    def test_only_values_with_the_word_are_rendered(self):
        rows = [item(value_obj={'time': n}) for n in range(5)] + [item(value_obj={'timestamp': MILLISECONDS})]
        with mock.patch.object(utils, 'render_indexeddb_value', wraps=utils.render_indexeddb_value) as render:
            self.assertEqual(FRIENDLY, interpret(*rows)[-1])
        self.assertEqual(1, render.call_count)


class TestValueContains(unittest.TestCase):
    """indexeddb_value_contains says what searching the rendered JSON would."""

    LEAVES = ['timestamp', 'a timestamp b', 'Timestamp', 'time\nstamp', '\u00e9"\\', '', None, True, 1, 1.5,
              float('nan'), b'timestamp', datetime.datetime(2021, 5, 1), datetime.date(2021, 5, 1),
              Color.timestamp, Color.red, re.compile('timestamp'), re.compile('x'), utils.ObjectMapKey('timestamp'),
              utils.ObjectMapKey(3), 2 ** 20000]

    def check(self, value):
        self.assertEqual('timestamp' in utils.render_indexeddb_value(value),
                         utils.indexeddb_value_contains(value, 'timestamp'))

    def _value(self, rng, depth):
        kind = rng.randrange(6) if depth else 0
        if kind == 0:
            return rng.choice(self.LEAVES)
        children = [self._value(rng, depth - 1) for _ in range(rng.randrange(4))]
        if kind == 1:
            return children
        if kind == 2:
            return tuple(children)
        if kind == 3:
            return {rng.choice(['a', 'b', 'timestamp', 1, utils.ObjectMapKey(c)]): c for c in children}
        return (Labelled if kind == 4 and rng.random() < 0.2 else Plain)(children)

    def test_each_kind_of_value(self):
        for number, value in enumerate(self.LEAVES):
            with self.subTest(number=number):
                self.check(value)

    def test_random_values(self):
        rng = random.Random(426)
        for _ in range(3000):
            self.check(self._value(rng, 4))

    def test_a_value_that_contains_itself(self):
        value = {'a': []}
        value['a'].append(value)
        self.check(value)
        value['b'] = 'timestamp'
        self.check(value)

    def test_a_deeply_nested_value(self):
        value = 'timestamp'
        for _ in range(100_000):
            value = [value]
        self.assertTrue(utils.indexeddb_value_contains(value, 'timestamp'))
        while isinstance(value, list):  # take it apart here, not in nested deallocations
            value = value.pop()


if __name__ == '__main__':
    unittest.main()
