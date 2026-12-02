"""The offline parts of tools/check_chrome_enum_coverage.py: nothing here touches the network."""
import importlib.util
import json
import pathlib
import tempfile
import unittest
import unittest.mock

from pyhindsight import chrome_enums

TOOL = pathlib.Path(__file__).resolve().parent.parent / 'tools' / 'check_chrome_enum_coverage.py'
spec = importlib.util.spec_from_file_location('check_chrome_enum_coverage', TOOL)
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)


def enum(values, read=(10, 20)):
    return {'read': list(read), 'missing': [], 'paths': [[['a/b.h'], read[0], read[1]]], 'values': values}


def value(number, name, first=10, last=20, **extra):
    return dict({'value': number, 'name': name, 'first': first, 'last': last, 'doc': ''}, **extra)


class TestCurrentValues(unittest.TestCase):

    def test_only_what_the_newest_release_has(self):
        entry = enum([value(0, 'A'), value(1, 'B', last=15), value(2, 'C', first=16)])
        self.assertEqual({0, 2}, set(tool.current_values(entry)))

    def test_bounds_and_second_names_are_not_values_to_decode(self):
        entry = enum([value(0, 'A'), value(0, 'A_FIRST', alias_of='A'), value(9, 'kMaxValue', sentinel=True)])
        self.assertEqual({0}, set(tool.current_values(entry)))


class TestCompare(unittest.TestCase):

    def _compare(self, table, entry):
        data = {'generated': '2026-01-01', 'enums': {'DownloadState': entry}}
        with unittest.mock.patch.object(chrome_enums, 'CHROMIUM_ENUMS', {'DownloadState': table}):
            return tool.compare(data)

    def test_a_value_chrome_added_is_reported(self):
        missing, retired, notes = self._compare({0: 'In Progress'}, enum([value(0, 'A'), value(1, 'B', first=14)]))
        self.assertEqual(['B'], [found['name'] for found in missing['DownloadState']])
        self.assertEqual(14, missing['DownloadState'][0]['first'])
        self.assertEqual({}, retired)
        self.assertEqual([], notes)

    def test_nothing_missing(self):
        missing, retired, _ = self._compare({0: 'In Progress', 1: 'Complete'},
                                            enum([value(0, 'A'), value(1, 'B')]))
        self.assertEqual({}, missing)
        self.assertEqual({}, retired)

    def test_a_value_chrome_dropped_is_listed_separately(self):
        missing, retired, _ = self._compare({0: 'In Progress', 7: 'Old'},
                                            enum([value(0, 'A'), value(7, 'GONE', last=15)]))
        self.assertEqual({}, missing)
        self.assertEqual({'DownloadState': {7: 15}}, retired)

    def test_keys_that_are_not_numbers_are_left_alone(self):
        # VISIT_SOURCE has a None key, for a visit_source row Chrome never wrote.
        missing, retired, _ = self._compare({None: 'Local', 0: 'Synced'}, enum([value(0, 'A')]))
        self.assertEqual({}, missing)
        self.assertEqual({}, retired)

    def test_an_enum_the_data_does_not_have(self):
        data = {'generated': '2026-01-01', 'enums': {}}
        with unittest.mock.patch.object(chrome_enums, 'CHROMIUM_ENUMS', {'DownloadState': {0: 'x'}}):
            missing, _, notes = tool.compare(data)
        self.assertEqual({}, missing)
        self.assertEqual(1, len(notes))
        self.assertIn('DownloadState', notes[0])


class TestOutput(unittest.TestCase):

    DATA = {'generated': '2026-01-01',
            'enums': {'DownloadState': enum([value(0, 'A'), value(4, 'NEW', first=14, doc='Something | odd.')])}}

    def _found(self):
        with unittest.mock.patch.object(chrome_enums, 'CHROMIUM_ENUMS', {'DownloadState': {0: 'A'}}):
            return tool.compare(self.DATA)

    def test_the_text_names_the_value_and_the_release(self):
        text = tool.as_text(self.DATA, *self._found())
        self.assertIn('NEW', text)
        self.assertIn('Chrome 14', text)

    def test_the_markdown_escapes_a_pipe_so_the_table_holds(self):
        markdown = tool.as_markdown(self.DATA, *self._found())
        self.assertIn(r'Something \| odd.', markdown)
        self.assertIn('| 4 | `NEW` | Chrome 14 |', markdown)

    def test_nothing_missing_says_so(self):
        with unittest.mock.patch.object(chrome_enums, 'CHROMIUM_ENUMS', {'DownloadState': {0: 'A', 4: 'B'}}):
            found = tool.compare(self.DATA)
        self.assertIn('decodes every value', tool.as_text(self.DATA, *found))


class TestMain(unittest.TestCase):

    def test_exit_one_and_a_body_written_when_something_is_missing(self):
        data = {'generated': '2026-01-01', 'enums': {'DownloadState': enum([value(0, 'A'), value(4, 'NEW')])}}
        with tempfile.TemporaryDirectory() as tmp:
            source = pathlib.Path(tmp) / 'chrome-enums.json'
            source.write_text(json.dumps(data), encoding='utf-8')
            body = pathlib.Path(tmp) / 'body.md'
            with unittest.mock.patch.object(chrome_enums, 'CHROMIUM_ENUMS', {'DownloadState': {0: 'A'}}):
                status = tool.main(['--data', str(source), '--markdown', str(body)])
            self.assertEqual(1, status)
            self.assertIn('`NEW`', body.read_text(encoding='utf-8'))

    def test_unreadable_data_exits_two_rather_than_looking_like_a_finding(self):
        self.assertEqual(2, tool.main(['--data', 'no/such/file.json']))


class TestTheTablesThemselves(unittest.TestCase):

    def test_every_table_has_an_enum_behind_it(self):
        for name, table in chrome_enums.CHROMIUM_ENUMS.items():
            with self.subTest(name=name):
                self.assertTrue(table)
                self.assertTrue(all(isinstance(label, str) for label in table.values()))

    def test_the_page_transition_tables_do_not_overlap(self):
        shared = set(chrome_enums.PAGE_TRANSITION_CORE) & set(chrome_enums.PAGE_TRANSITION_QUALIFIER)
        self.assertEqual(set(), shared)


if __name__ == '__main__':
    unittest.main()
