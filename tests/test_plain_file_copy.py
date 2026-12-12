"""Firefox's non-SQLite files are read through a temp copy, as its databases are (#438).

Before, open_sqlite_db copied each database to the temp directory, but the parsers for
HSTS, logins, preferences, extensions, sessionstore, bookmark backups and the cache2
entries opened their files in the profile directly.
"""
import datetime
import json
import os
import shutil
import struct
import tempfile
import unittest

from pyhindsight.browsers.firefox import Firefox

FIXTURE_DIR = os.path.join('tests', 'fixtures', 'firefox')
CACHE_ENTRY = 'FIXTUREENTRY00000000000000000000FIXTURE0'


def _mozlz4(data):
    """Frame data as mozLz4, as one literal-only LZ4 block."""
    n = len(data)
    if n < 15:
        block = bytes([n << 4])
    else:
        rest = n - 15
        block = b'\xf0' + b'\xff' * (rest // 255) + bytes([rest % 255])
    return b'mozLz40\x00' + struct.pack('<I', n) + block + data


class CopyTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.temp_dir = os.path.join(self.root, 'temp')

    def make_firefox(self, profile, **kwargs):
        ff = Firefox(profile, temp_dir=self.temp_dir, timezone=datetime.UTC, **kwargs)
        ff.parsed_artifacts = []
        ff.parsed_storage = []
        ff.preferences = []
        self.addCleanup(ff.remove_temp_dir)
        return ff

    def record_copies(self, ff):
        """Record the source of every file ff reads through open_copy."""
        read = []
        real_open_copy = ff.open_copy

        def open_copy(path, *args, **kwargs):
            read.append(path)
            return real_open_copy(path, *args, **kwargs)

        ff.open_copy = open_copy
        return read

    def assert_same_files(self, expected, read):
        # Hindsight reads through the extended-length form (\?\...) on Windows, so the
        # paths are compared as files rather than as strings.
        self.assertEqual(len(expected), len(read), read)
        for path in expected:
            self.assertTrue(any(os.path.samefile(path, other) for other in read),
                            f'{path} was not read through a copy; read: {read}')

    @staticmethod
    def fail_copy_of(ff, failing_name):
        """Make ff's copy of any file named failing_name fail, as a full temp volume would."""
        real_open_copy = ff.open_copy

        def open_copy(path, *args, **kwargs):
            if os.path.basename(path) == failing_name:
                raise OSError(28, 'No space left on device')
            return real_open_copy(path, *args, **kwargs)

        ff.open_copy = open_copy

    def assert_no_copies_left(self, ff):
        if ff._copy_dir is not None:
            self.assertEqual([], os.listdir(ff._copy_dir))


class TestOpenCopy(CopyTestCase):
    def setUp(self):
        super().setUp()
        self.source = os.path.join(self.root, 'logins.json')
        with open(self.source, 'w', encoding='utf-8') as f:
            f.write('{"logins": []}')
        self.ff = self.make_firefox(self.root)

    def test_reads_a_copy_in_the_copy_dir_and_deletes_it_after(self):
        with self.ff.open_copy(self.source, 'r', encoding='utf-8') as fh:
            self.assertEqual('{"logins": []}', fh.read())
            copy_path = os.path.abspath(fh.name)
            self.assertNotEqual(os.path.abspath(self.source), copy_path)
            self.assertEqual(os.path.abspath(self.ff.copy_dir()), os.path.dirname(copy_path))
        self.assertFalse(os.path.exists(copy_path))
        self.assertTrue(os.path.isfile(self.source))
        self.assert_no_copies_left(self.ff)

    def test_the_copy_is_deleted_when_reading_it_raises(self):
        with self.assertRaises(ValueError), self.ff.open_copy(self.source) as fh:
            raise ValueError(fh.name)
        self.assert_no_copies_left(self.ff)

    def test_same_named_files_get_separate_copies(self):
        other_dir = os.path.join(self.root, 'other')
        os.makedirs(other_dir)
        other = os.path.join(other_dir, 'logins.json')
        with open(other, 'w', encoding='utf-8') as f:
            f.write('other')
        with self.ff.open_copy(self.source, 'r') as first, self.ff.open_copy(other, 'r') as second:
            self.assertNotEqual(first.name, second.name)
            self.assertEqual('{"logins": []}', first.read())
            self.assertEqual('other', second.read())

    def test_the_copy_name_does_not_grow_with_the_source_name(self):
        # A source name near the filesystem's limit must not push its copy's name past it.
        long_source = os.path.join(self.root, 'b' * 120 + '.json')
        with open(long_source, 'w', encoding='utf-8') as f:
            f.write('long')
        with self.ff.open_copy(long_source, 'r') as fh:
            self.assertEqual('long', fh.read())
            self.assertLess(len(os.path.basename(fh.name)), 32)

    def test_a_missing_file_raises_oserror_and_leaves_nothing(self):
        with self.assertRaises(OSError), self.ff.open_copy(os.path.join(self.root, 'gone.json')):
            pass
        self.assert_no_copies_left(self.ff)


class TestFirefoxReadsThroughCopies(CopyTestCase):
    def setUp(self):
        super().setUp()
        self.profile = os.path.join(self.root, 'profile')
        os.makedirs(os.path.join(self.profile, 'sessionstore-backups'))
        os.makedirs(os.path.join(self.profile, 'bookmarkbackups'))
        for name in ('logins.json', 'extensions.json', 'prefs.js'):
            shutil.copyfile(os.path.join(FIXTURE_DIR, name), os.path.join(self.profile, name))
        with open(os.path.join(self.profile, 'SiteSecurityServiceState.bin'), 'wb') as f:
            f.write(b'\x00' * 64)

        session = json.dumps({'windows': []}).encode()
        for name in ('sessionstore.jsonlz4', os.path.join('sessionstore-backups', 'recovery.jsonlz4')):
            with open(os.path.join(self.profile, name), 'wb') as f:
                f.write(_mozlz4(session))

        tree = {'children': [{'typeCode': 1, 'title': 'Example', 'uri': 'https://example.com/',
                              'dateAdded': 1700000000000000}]}
        backups = os.path.join(self.profile, 'bookmarkbackups')
        with open(os.path.join(backups, 'bookmarks-2024-01-01.jsonlz4'), 'wb') as f:
            f.write(_mozlz4(json.dumps(tree).encode()))
        with open(os.path.join(backups, 'bookmarks-2024-01-02.json'), 'w', encoding='utf-8') as f:
            json.dump(tree, f)

        self.ff = self.make_firefox(self.profile)
        self.read = self.record_copies(self.ff)

    def assert_read_through_copies(self, *names):
        self.assert_same_files([os.path.join(self.profile, name) for name in names], self.read)
        self.assert_no_copies_left(self.ff)

    def test_hsts(self):
        self.assertIsNotNone(self.ff.get_hsts(self.ff.profile_path))
        self.assert_read_through_copies('SiteSecurityServiceState.bin')

    def test_logins(self):
        self.assertTrue(self.ff.get_logins(self.ff.profile_path))
        self.assert_read_through_copies('logins.json')

    def test_preferences(self):
        self.assertTrue(self.ff.get_preferences(self.ff.profile_path))
        self.assert_read_through_copies('prefs.js')

    def test_extensions(self):
        self.assertTrue(self.ff.get_extensions(self.ff.profile_path))
        self.assert_read_through_copies('extensions.json')

    def test_sessionstore(self):
        self.assertEqual(0, self.ff.get_sessionstore(self.ff.profile_path).unparsed_sources)
        self.assert_read_through_copies(
            'sessionstore.jsonlz4', os.path.join('sessionstore-backups', 'recovery.jsonlz4'))

    def test_bookmark_backups(self):
        result = self.ff.get_bookmark_backups(self.ff.profile_path)
        self.assertEqual((2, 0), (result.count, result.unparsed_sources))
        self.assert_read_through_copies(
            os.path.join('bookmarkbackups', 'bookmarks-2024-01-01.jsonlz4'),
            os.path.join('bookmarkbackups', 'bookmarks-2024-01-02.json'))

    def test_source_item_names_the_original_not_the_copy(self):
        self.ff.get_logins(self.ff.profile_path)
        self.assertTrue(self.ff.parsed_artifacts)
        for item in self.ff.parsed_artifacts:
            self.assertEqual('logins.json', item.source_item)

    def test_a_file_gone_before_it_is_copied_fails_the_parse(self):
        real_open_copy = self.ff.open_copy

        def remove_then_open_copy(path, *args, **kwargs):
            os.remove(path)
            return real_open_copy(path, *args, **kwargs)

        self.ff.open_copy = remove_then_open_copy
        self.assertIsNone(self.ff.get_logins(self.ff.profile_path))
        self.assert_no_copies_left(self.ff)

    def test_a_sessionstore_snapshot_that_cannot_be_copied_is_an_unparsed_source(self):
        self.fail_copy_of(self.ff, 'recovery.jsonlz4')
        result = self.ff.get_sessionstore(self.ff.profile_path)
        # The current snapshot is still read; the failed one is reported, not dropped.
        self.assertEqual(1, result.unparsed_sources)
        self.assert_no_copies_left(self.ff)

    def test_a_bookmark_backup_that_cannot_be_copied_is_an_unparsed_source(self):
        self.fail_copy_of(self.ff, 'bookmarks-2024-01-01.jsonlz4')
        result = self.ff.get_bookmark_backups(self.ff.profile_path)
        self.assertEqual(1, result.unparsed_sources)
        # The other backup is still parsed.
        self.assertEqual(1, result.count)
        self.assert_no_copies_left(self.ff)


class TestCacheReadsThroughCopies(CopyTestCase):
    def test_a_cache_outside_the_profile_is_read_through_copies(self):
        profile = os.path.join(self.root, 'profile')
        os.makedirs(profile)
        cache_root = os.path.join(self.root, 'cache')
        entries = os.path.join(cache_root, 'cache2', 'entries')
        os.makedirs(entries)
        shutil.copyfile(os.path.join(FIXTURE_DIR, 'cache2', 'entries', CACHE_ENTRY),
                        os.path.join(entries, CACHE_ENTRY))

        ff = self.make_firefox(profile, cache_path=cache_root)
        read = self.record_copies(ff)
        resolved = ff._resolve_cache_dir()
        self.assertTrue(os.path.samefile(entries, resolved))

        result = ff.get_cache(resolved)
        self.assertEqual((1, 0), (result.count, result.unparsed_sources))
        self.assert_same_files([os.path.join(entries, CACHE_ENTRY)], read)
        self.assert_no_copies_left(ff)

    def test_an_entry_that_cannot_be_copied_is_an_unparsed_source_not_a_skipped_one(self):
        profile = os.path.join(self.root, 'profile')
        entries = os.path.join(profile, 'cache2', 'entries')
        os.makedirs(entries)
        source = os.path.join(FIXTURE_DIR, 'cache2', 'entries', CACHE_ENTRY)
        shutil.copyfile(source, os.path.join(entries, CACHE_ENTRY))
        shutil.copyfile(source, os.path.join(entries, 'SECOND' + CACHE_ENTRY[6:]))

        ff = self.make_firefox(profile)
        self.fail_copy_of(ff, CACHE_ENTRY)
        result = ff.get_cache(ff._resolve_cache_dir())
        self.assertEqual((1, 1), (result.count, result.unparsed_sources))
        self.assert_no_copies_left(ff)

    def change_entry_before_it_is_copied(self, ff, change):
        """Run change(path) on a cache entry just before ff copies it, as a live browser might."""
        real_open_copy = ff.open_copy

        def open_copy(path, *args, **kwargs):
            if os.path.basename(path) == CACHE_ENTRY:
                change(path)
            return real_open_copy(path, *args, **kwargs)

        ff.open_copy = open_copy

    def make_profile_with_entry(self, content):
        profile = os.path.join(self.root, 'profile')
        entries = os.path.join(profile, 'cache2', 'entries')
        os.makedirs(entries)
        with open(os.path.join(entries, CACHE_ENTRY), 'wb') as f:
            f.write(content)
        return profile

    def test_an_entry_gone_before_it_is_copied_is_an_unparsed_source(self):
        with open(os.path.join(FIXTURE_DIR, 'cache2', 'entries', CACHE_ENTRY), 'rb') as f:
            profile = self.make_profile_with_entry(f.read())
        ff = self.make_firefox(profile)
        self.change_entry_before_it_is_copied(ff, os.remove)
        result = ff.get_cache(ff._resolve_cache_dir())
        self.assertEqual((0, 1), (result.count, result.unparsed_sources))
        self.assert_no_copies_left(ff)

    def test_the_size_used_is_the_copied_files_not_one_taken_before_the_copy(self):
        # The entry is too small to be one when it is listed, and is rewritten whole
        # before it is copied. Sizing the path first rejected the full entry the copy holds.
        with open(os.path.join(FIXTURE_DIR, 'cache2', 'entries', CACHE_ENTRY), 'rb') as f:
            full_entry = f.read()
        profile = self.make_profile_with_entry(b'partial')
        ff = self.make_firefox(profile)

        def rewrite(path):
            with open(path, 'wb') as fh:
                fh.write(full_entry)

        self.change_entry_before_it_is_copied(ff, rewrite)
        result = ff.get_cache(ff._resolve_cache_dir())
        self.assertEqual((1, 0), (result.count, result.unparsed_sources))
        self.assert_no_copies_left(ff)


if __name__ == '__main__':
    unittest.main()
