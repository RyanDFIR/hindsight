"""friendly_date accepts every epoch shape to_datetime accepts.

A float epoch is what `datetime.timestamp()` returns and what `to_datetime`
converts happily, but `friendly_date` only converted str and int, so the float
fell through to `timestamp.microsecond` and raised AttributeError.
"""

import datetime
import unittest

from pyhindsight.utils import friendly_date, to_datetime

MOMENT = datetime.datetime(2026, 12, 7, 15, 30, 12, 345678, tzinfo=datetime.UTC)


class TestFriendlyDateEpochFloat(unittest.TestCase):
    def test_a_float_epoch_matches_the_datetime(self):
        self.assertEqual(friendly_date(MOMENT.timestamp()), friendly_date(MOMENT))

    def test_a_float_epoch_does_not_raise(self):
        self.assertEqual(friendly_date(1.5), friendly_date(to_datetime(1.5)))

    def test_integer_and_string_epochs_are_unchanged(self):
        self.assertEqual(friendly_date(int(MOMENT.timestamp())),
                         friendly_date(to_datetime(int(MOMENT.timestamp()))))
        self.assertEqual(friendly_date('0'), friendly_date(to_datetime('0')))

    def test_none_and_datetime_are_unchanged(self):
        self.assertEqual(friendly_date(None), '')
        self.assertEqual(friendly_date(MOMENT), '2026-12-07 15:30:12.345678')


if __name__ == '__main__':
    unittest.main()
