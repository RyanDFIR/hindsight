import datetime
import json
import os
import shutil
import sqlite3
import tempfile
import unittest

import openpyxl

from pyhindsight import utils
from pyhindsight.analysis import AnalysisSession, profile_relative_path

UTC = datetime.timezone.utc
FIXTURE_DIR = os.path.join('tests', 'fixtures', 'firefox')


class TestProfileRelativePath(unittest.TestCase):

    def setUp(self):
        self.profile = os.path.abspath(os.path.join('cases', 'Default'))

    def test_a_path_under_the_profile_is_made_relative(self):
        source = os.path.join(self.profile, 'Local Storage', 'leveldb', '000005.ldb')
        self.assertEqual(os.path.join('Local Storage', 'leveldb', '000005.ldb'),
                         profile_relative_path(source, self.profile))

    def test_a_path_outside_the_profile_stays_absolute(self):
        # A Firefox cache that Windows keeps beside the profile, for instance.
        source = os.path.abspath(os.path.join('cases', 'Cache', 'entries', 'ABC'))
        self.assertEqual(source, profile_relative_path(source, self.profile))

    def test_a_child_whose_name_starts_with_two_dots_is_relative(self):
        # Inside the profile: only a first component of exactly .. means outside it.
        source = os.path.join(self.profile, '..hidden', 'data')
        self.assertEqual(os.path.join('..hidden', 'data'),
                         profile_relative_path(source, self.profile))

    def test_the_profiles_parent_stays_absolute(self):
        parent = os.path.dirname(self.profile)
        self.assertEqual(parent, profile_relative_path(parent, self.profile))

    def test_no_source_is_none(self):
        self.assertIsNone(profile_relative_path(None, self.profile))
        self.assertIsNone(profile_relative_path('', self.profile))

    def test_no_profile_keeps_the_source(self):
        source = os.path.join(self.profile, 'History')
        self.assertEqual(source, profile_relative_path(source, None))

    def test_a_sibling_whose_name_starts_with_the_profiles_stays_absolute(self):
        # "Default-backup" starts with "Default" but sits beside it (#432).
        source = self.profile + '-backup' + os.sep + 'History'
        self.assertEqual(source, profile_relative_path(source, self.profile))

    @unittest.skipUnless(os.name == 'nt', 'the extended-length form is Windows')
    def test_a_long_form_source_under_a_plain_profile_is_relative(self):
        # relpath() takes \\?\C: and C: for different drives, so the two forms have to
        # be compared alike, or a record inside the profile is given its full path.
        source = utils.long_path(os.path.join(self.profile, 'History'))
        self.assertEqual('History', profile_relative_path(source, self.profile))
        self.assertEqual('History', profile_relative_path(
            os.path.join(self.profile, 'History'), utils.long_path(self.profile)))

    @unittest.skipUnless(os.name == 'nt', 'drives are Windows')
    def test_another_drive_stays_absolute(self):
        self.assertEqual('E:\\evidence\\000003.log',
                         profile_relative_path('E:\\evidence\\000003.log', 'C:\\cases\\Default'))


class TestTheThreeFormatsAgree(unittest.TestCase):
    """Storage records name their source the same way in XLSX, SQLite and JSONL.

    The XLSX Storage sheet showed the path relative to the profile while SQLite and
    JSONL carried only the absolute one, so one record had different strings in the
    three outputs (#342).
    """

    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.mkdtemp()
        session = AnalysisSession(input_path=FIXTURE_DIR, no_copy=True, temp_dir=cls.temp,
                                  timezone=UTC)
        assert session.run()
        cls.session = session
        session.generate_excel(os.path.join(cls.temp, 'o.xlsx'))
        session.generate_sqlite(os.path.join(cls.temp, 'o.sqlite'))
        session.generate_jsonl(os.path.join(cls.temp, 'o.jsonl'))

        db = sqlite3.connect(os.path.join(cls.temp, 'o.sqlite'))
        db.row_factory = sqlite3.Row
        cls.sql = [dict(r) for r in db.execute('SELECT * FROM storage')]
        db.close()
        with open(os.path.join(cls.temp, 'o.jsonl'), encoding='utf-8') as f:
            cls.jsonl = [json.loads(line) for line in f if line.strip()]
        wb = openpyxl.load_workbook(os.path.join(cls.temp, 'o.xlsx'), read_only=True)
        cls.xlsx = [row for row in wb['Storage'].iter_rows(min_row=3, values_only=True)
                    if row and row[0] is not None]
        wb.close()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.temp, ignore_errors=True)

    def test_the_fixture_has_storage_records(self):
        self.assertTrue(self.sql)
        self.assertEqual(len(self.sql), len(self.xlsx))

    def test_source_path_is_absolute_on_every_storage_record(self):
        # Firefox's local storage and IndexedDB stored it relative to the profile, the
        # only records that did.
        for row in self.sql:
            with self.subTest(type=row['type']):
                self.assertTrue(os.path.isabs(row['source_path']), row['source_path'])

    def test_profile_and_source_item_make_the_source_path(self):
        for row in self.sql:
            with self.subTest(type=row['type']):
                self.assertFalse(os.path.isabs(row['source_item']), row['source_item'])
                self.assertEqual(os.path.normpath(row['source_path']),
                                 os.path.normpath(os.path.join(row['profile'], row['source_item'])))

    def test_sqlite_and_xlsx_agree(self):
        self.assertEqual(sorted((r['type'], r['source_item']) for r in self.sql),
                         sorted((r[0], r[7]) for r in self.xlsx))

    def test_jsonl_agrees(self):
        storage = [r for r in self.jsonl
                   if r.get('data_type', '').split(':')[1:2] in (['local_storage'], ['indexeddb'])]
        self.assertEqual(len(self.sql), len(storage))
        self.assertEqual(sorted(r['source_item'] for r in self.sql),
                         sorted(r['source_item'] for r in storage))
        for record in storage:
            self.assertTrue(os.path.isabs(record['source_path']))

    def test_timeline_records_are_untouched(self):
        # They already carried a relative source_item and no source_path.
        for item in self.session.parsed_artifacts[:50]:
            self.assertFalse(hasattr(item, 'source_path') and item.source_path)


if __name__ == '__main__':
    unittest.main()
