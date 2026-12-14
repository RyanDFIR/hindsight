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
        self.assertEqual(stats['keys'], {'url': 2, 'title': 2, 'nav_index': 2})
        self.assertEqual(stats['max_len']['url'], len('https://example.com/a'))
        self.assertEqual(stats['max_len']['title'], 1)
        # Non-string values are counted as fields but carry no length.
        self.assertNotIn('nav_index', stats['max_len'])

    def test_a_field_on_some_rows_only(self):
        rows = [{'a': 'x', 'b': 'y'}, {'a': 'xx'}]
        stats = _field_stats(rows)
        self.assertEqual(stats['keys'], {'a': 2, 'b': 1})
        self.assertEqual(stats['max_len'], {'a': 2, 'b': 1})

    def test_the_median_averages_the_two_middle_lengths_of_an_even_sample(self):
        rows = [{'v': 'a'}, {'v': 'bb'}, {'v': 'ccc'}, {'v': 'dddd'}]
        stats = _field_stats(rows)
        # (2 + 3) // 2 = 2, deterministic and integer
        self.assertEqual(stats['median_len']['v'], 2)

    def test_the_median_of_an_odd_sample_is_the_middle_length(self):
        rows = [{'v': 'a'}, {'v': 'bb'}, {'v': 'ccc'}]
        self.assertEqual(_field_stats(rows)['median_len']['v'], 2)

    def test_the_corpus_root_is_replaced_so_lengths_do_not_depend_on_the_checkout(self):
        rows = [
            {'path': 'D:/corpus/chrome/History'},
            {'path': 'D:/corpus/chrome/History'},
        ]
        stats = _field_stats(rows, root_prefix='D:/corpus')
        self.assertEqual(stats['max_len']['path'], len('<corpus>/chrome/History'))

    def test_a_backslashed_windows_path_is_also_made_relative(self):
        # Output paths use the writing OS's separators. Before this was handled, every
        # profile and source_path length differed between a Windows-generated baseline
        # and a Linux run.
        stats = _field_stats([{'path': 'D:\\corpus\\chrome\\History'}],
                             root_prefix='D:/corpus')
        self.assertEqual(stats['max_len']['path'], len('<corpus>/chrome/History'))

    def test_a_sibling_directory_sharing_the_prefix_is_left_alone(self):
        stats = _field_stats([{'path': '/data/corpus-old/file'}], root_prefix='/data/corpus')
        self.assertEqual(stats['max_len']['path'], len('/data/corpus-old/file'))

    def test_the_parser_version_is_counted_but_not_measured(self):
        stats = _field_stats([{'parser': 'hindsight/2026.12'}])
        self.assertEqual(stats['keys'], {'parser': 1})
        self.assertNotIn('parser', stats['max_len'])
        self.assertNotIn('parser', stats['median_len'])

    def test_empty_row_set(self):
        self.assertEqual(
            _field_stats([]),
            {'rows': 0, 'keys': {}, 'max_len': {}, 'median_len': {}},
        )


class TestFieldDiff(unittest.TestCase):
    def baseline(self, presence=None, max_len=None, median=None, rows=2):
        max_len = dict(max_len or {})
        return {'history': {
            'rows': rows,
            'keys': dict(presence or {k: rows for k in max_len}),
            'max_len': max_len,
            'median_len': dict(median or max_len),
        }}

    def test_identical_statistics_produce_no_problems(self):
        stats = self.baseline(max_len={'url': 40})
        self.assertEqual(_field_diff(stats, stats), [])

    def test_a_shrinking_maximum_is_reported(self):
        before = self.baseline({'title': 2}, {'title': 95})
        after = self.baseline({'title': 2}, {'title': 50})
        self.assertIn('history.title: max length 95 -> 50', _field_diff(before, after))

    def test_a_vanished_field_is_reported(self):
        before = self.baseline({'url': 2, 'title': 2}, {'url': 40, 'title': 20})
        after = self.baseline({'url': 2}, {'url': 40})
        self.assertEqual(['history: field no longer present: title'],
                         _field_diff(before, after))

    def test_a_field_that_stops_holding_strings_is_reported(self):
        before = self.baseline({'id': 2}, {'id': 4})
        after = self.baseline({'id': 2}, {})
        self.assertEqual(['history.id: no longer holds a string'],
                         _field_diff(before, after))

    def test_a_new_field_is_reported(self):
        before = self.baseline({'url': 2}, {'url': 40})
        after = self.baseline({'url': 2, 'extra': 2}, {'url': 40, 'extra': 3})
        self.assertIn('history: new field: extra', _field_diff(before, after))

    def test_a_presence_change_is_reported(self):
        before = self.baseline({'title': 2}, {'title': 10})
        after = self.baseline({'title': 1}, {'title': 10})
        self.assertIn('history.title: presence 2 -> 1', _field_diff(before, after))

    def test_a_row_count_change_is_left_to_the_data_type_counts(self):
        # diff() already reports "history 2 -> 1" from data_types.
        before = self.baseline({'url': 2}, {'url': 40}, rows=2)
        after = self.baseline({'url': 1}, {'url': 40}, rows=1)
        self.assertEqual(['history.url: presence 2 -> 1'], _field_diff(before, after))

    def test_a_median_shift_is_reported(self):
        before = self.baseline({'title': 2}, {'title': 95}, {'title': 40})
        after = self.baseline({'title': 2}, {'title': 95}, {'title': 12})
        self.assertIn('history.title: median length 40 -> 12', _field_diff(before, after))

    def test_a_data_type_without_statistics_is_reported(self):
        before = self.baseline({'url': 2}, {'url': 40})
        self.assertIn('history: field statistics no longer reported',
                      _field_diff(before, {}))


class TestOldBaselineCompatibility(unittest.TestCase):
    """A baseline written before this change has no 'fields' key."""

    def test_diff_skips_field_comparison_when_a_side_lacks_it(self):
        from tests.corpus.runner import diff

        old = {'total_records': 1, 'data_types': {'history': 1}, 'profiles': {}}
        new = {'total_records': 1, 'data_types': {'history': 1},
               'fields': {'history': {'rows': 1, 'keys': {'url': 1},
                                      'max_len': {'url': 4}, 'median_len': {'url': 4}}},
               'profiles': {}}
        self.assertEqual(diff(old, new), [])
        self.assertEqual(diff(new, old), [])


if __name__ == '__main__':
    unittest.main()
