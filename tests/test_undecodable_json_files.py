"""When a Preferences or Bookmarks file can't be decoded, the log says what the file
holds, so an empty, zero-filled or binary file reads as a finding about the evidence
rather than as Hindsight failing."""

import os
import shutil
import tempfile
import unittest

from pyhindsight.browsers.chrome import Chrome

CHROME_LOG = 'pyhindsight.browsers.chrome'


class UndecodableFileTest(unittest.TestCase):
    def setUp(self):
        self.profile = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.profile, ignore_errors=True)
        self.chrome = Chrome(self.profile, version=[130], no_copy=True)
        self.chrome.parsed_artifacts = []
        self.chrome.preferences = []

    def write(self, name, data):
        with open(os.path.join(self.profile, name), 'wb') as f:
            f.write(data)

    def error_log(self, load):
        with self.assertLogs(CHROME_LOG, level='ERROR') as logs:
            self.assertIsNone(load())
        return '\n'.join(logs.output)

    def preferences_error(self, data):
        self.write('Preferences', data)
        return self.error_log(lambda: self.chrome.get_preferences(self.profile, 'Preferences'))

    def bookmarks_error(self, data):
        self.write('Bookmarks', data)
        return self.error_log(lambda: self.chrome.get_bookmarks(self.profile, 'Bookmarks', [130]))


class TestPreferences(UndecodableFileTest):
    def test_an_empty_file_is_reported_as_empty(self):
        self.assertIn('file is 0 bytes', self.preferences_error(b''))

    def test_a_zero_filled_file_is_reported_as_null_bytes(self):
        message = self.preferences_error(b'\x00' * 4096)
        self.assertIn('file is 4096 bytes', message)
        self.assertIn('all null bytes', message)

    def test_a_file_zeroed_only_at_the_start_says_how_far_the_nulls_go(self):
        message = self.preferences_error(b'\x00' * 4096 + b'{"browser": {"enabled": true}}')
        self.assertIn('file is 4126 bytes, first 4096 bytes are null', message)
        self.assertNotIn('identified as', message)

    def test_nulls_spanning_several_read_chunks_are_counted(self):
        message = self.preferences_error(b'\x00' * 70000 + b'\x7b\x22')
        self.assertIn('file is 70002 bytes, first 70000 bytes are null', message)

    def test_a_binary_file_shows_its_first_bytes(self):
        message = self.preferences_error(b'\x8f\x13\xc4\x7e\x02\xaa')
        self.assertIn('file is 6 bytes', message)
        self.assertIn('8f 13 c4 7e 02 aa', message)


class TestBookmarks(UndecodableFileTest):
    def test_an_empty_file_is_reported_as_empty(self):
        self.assertIn('file is 0 bytes', self.bookmarks_error(b''))

    def test_a_zero_filled_file_is_reported_as_null_bytes(self):
        message = self.bookmarks_error(b'\x00' * 512)
        self.assertIn('file is 512 bytes', message)
        self.assertIn('all null bytes', message)

    def test_a_file_puremagic_recognizes_is_named(self):
        message = self.bookmarks_error(b'%PDF-1.4\n%\xe2\xe3\xcf\xd3\n')
        self.assertIn('25 50 44 46', message)
        self.assertIn('Portable Document Format', message)


class TestDescribeFile(unittest.TestCase):
    def test_a_missing_file_says_so(self):
        self.assertIn('could not be read',
                      Chrome.describe_file_contents(os.path.join(tempfile.gettempdir(),
                                                                 'no-such-hindsight-file')))

    def test_a_directory_is_not_reported_as_an_empty_file(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        self.assertEqual('path is a directory, not a file', Chrome.describe_file_contents(directory))


if __name__ == '__main__':
    unittest.main()
