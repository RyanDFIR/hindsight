"""Field presence and length statistics in the corpus baselines.

Counts stay right while the values inside the rows change. These tests pin the
layer that makes a truncated or vanished field visible without a corpus on disk.
"""

import unittest

from tests.corpus.runner import _field_diff, _field_stats


class TestFieldStats(unittest.TestCase):
    def test_presence_and_lengths(self):
        rows = [
            {'url': 'https://example.com/a', 'title': 'A', 'nav_index': 1},
            {'url': 'https://example.com/b', 'title': '', 'nav_index': 2},
        ]
        stats = _field_stats(rows)
        self.assertEqual(stats['rows'], 2)
        self.assertEqual(stats['keys'], 3)
        self.assertEqual(stats['max_len']['url'], len('https://example.com/a'))
        self.assertEqual(stats['max_len']['title'], 1)
        # Non-string values are counted as fields but carry no length.
        self.assertNotIn('nav_index', stats['max_len'])

    def test_a_field_on_some_rows_only(self):
        rows = [{'a': 'x', 'b': 'y'}, {'a': 'xx'}]
        stats = _field_stats(rows)
        self.assertEqual(stats['keys'], 2)
        self.assertEqual(stats['max_len'], {'a': 2, 'b': 1})

    def test_empty_row_set(self):
        self.assertEqual(_field_stats([]), {'rows': 0, 'keys': 0,
                                            'max_len': {}, 'median_len': {}})


class TestFieldDiff(unittest.TestCase):
    def baseline(self, max_len, median=None, rows=2):
        return {'history': {'rows': rows, 'keys': len(max_len),
                            'max_len': dict(max_len),
                            'median_len': dict(median or max_len)}}

    def test_identical_statistics_produce_no_problems(self):
        stats = self.baseline({'url': 40})
        self.assertEqual(_field_diff(stats, stats), [])

    def test_a_shrinking_maximum_is_reported(self):
        before = self.baseline({'title': 95})
        after = self.baseline({'title': 50})
        problems = _field_diff(before, after)
        self.assertIn('history.title: max length 95 -> 50', problems)

    def test_a_vanished_field_is_reported(self):
        before = self.baseline({'url': 40, 'title': 20})
        after = self.baseline({'url': 40})
        self.assertIn('history: string field no longer present: title',
                      _field_diff(before, after))

    def test_a_new_field_is_reported(self):
        before = self.baseline({'url': 40})
        after = self.baseline({'url': 40, 'extra': 3})
        self.assertIn('history: new string field: extra', _field_diff(before, after))

    def test_a_row_count_change_is_reported(self):
        before = self.baseline({'url': 40}, rows=2)
        after = self.baseline({'url': 40}, rows=1)
        self.assertIn('history: rows 2 -> 1', _field_diff(before, after))

    def test_a_median_shift_is_reported(self):
        before = self.baseline({'title': 95}, median={'title': 40})
        after = self.baseline({'title': 95}, median={'title': 12})
        self.assertIn('history.title: median length 40 -> 12',
                      _field_diff(before, after))

    def test_a_data_type_without_statistics_is_reported(self):
        before = self.baseline({'url': 40})
        after = {}
        self.assertIn('history: field statistics no longer reported',
                      _field_diff(before, after))


class TestOldBaselineCompatibility(unittest.TestCase):
    """A baseline written before this change has no 'fields' key."""

    def test_diff_skips_field_comparison_when_a_side_lacks_it(self):
        from tests.corpus.runner import diff

        old = {'total_records': 1, 'data_types': {'history': 1}, 'profiles': {}}
        new = {'total_records': 1, 'data_types': {'history': 1},
               'fields': {'history': {'rows': 1, 'keys': 1,
                                      'max_len': {'url': 4}, 'median_len': {'url': 4}}},
               'profiles': {}}
        self.assertEqual(diff(old, new), [])
        self.assertEqual(diff(new, old), [])


if __name__ == '__main__':
    unittest.main()
