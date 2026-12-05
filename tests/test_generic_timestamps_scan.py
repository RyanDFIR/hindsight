import random
import re
import time
import unittest

from pyhindsight.plugins.generic_timestamps import find_labelled_timestamp

# What the plugin used to run. find_labelled_timestamp must agree with it exactly.
OLD_RE = re.compile(r'timestamp.*?(\d{10,17})')


def old(value):
    m = OLD_RE.search(value)
    return m.group(1) if m else None


class TestLabelledTimestampScan(unittest.TestCase):

    CASES = [
        '',
        'no label here 1700000000',
        'timestamp',
        '{"timestamp": 1700000000123}',
        '{"timestamp":"x","t2":1700000000}',
        'timestamp123456789012345678901',       # longer than 17 digits: first 17 taken
        'timestamp 123456789 then 1700000000',  # nine digits do not count
        'timestamp 12345678901 x timestamp 1700000000',
        '1700000000 before timestamp, none after',
        'timestamp\n1700000000',                # '.' stops at the newline
        'line one\nx timestamp: 1700000000999 y',
        'timestamp a\ntimestamp b 1700000000',
        'timestamptimestamp1700000000',
        '{"lastTimestamp": 1690000000000, "timestamp": 5}',
        'timestamp ١٢٣٤٥٦٧٨٩٠',                 # \d takes other scripts' digits too
    ]

    def test_agrees_with_the_regex(self):
        for value in self.CASES:
            with self.subTest(value=value):
                self.assertEqual(old(value), find_labelled_timestamp(value))

    def test_agrees_with_the_regex_on_random_values(self):
        rng = random.Random(328)
        pieces = ['timestamp', '\n', '1', '17000000001', '123456789', 'x', ' ', '"', '9' * 20]
        for _ in range(3000):
            value = ''.join(rng.choice(pieces) for _ in range(rng.randint(0, 12)))
            with self.subTest(value=value):
                self.assertEqual(old(value), find_labelled_timestamp(value))

    def test_many_labels_without_digits_scan_quickly(self):
        # The regex took about six minutes on this; it is quadratic in such a value.
        value = '{"timestamp": 5}, ' * 30_000
        start = time.perf_counter()
        self.assertIsNone(find_labelled_timestamp(value))
        self.assertLess(time.perf_counter() - start, 2)


if __name__ == '__main__':
    unittest.main()
