import datetime
import os
import shutil
import tempfile
import unittest

from pyhindsight import utils
from pyhindsight.browsers.firefox import Firefox


FIXTURE_DIR = os.path.join('tests', 'fixtures', 'firefox')
CACHE_DIR = os.path.join(FIXTURE_DIR, 'cache2', 'entries')


def _make_firefox():
    ff = Firefox(FIXTURE_DIR, no_copy=True, temp_dir=None,
                 timezone=datetime.timezone.utc)
    ff.parsed_artifacts = []
    ff.parsed_storage = []
    ff.preferences = []
    return ff


class TestFirefoxCache2(unittest.TestCase):
    def test_parse_entry_unpacks_header(self):
        entry_path = os.path.join(
            CACHE_DIR, 'FIXTUREENTRY00000000000000000000FIXTURE0')
        parsed = Firefox._parse_cache2_entry(entry_path)
        self.assertIsNotNone(parsed)

        self.assertEqual(parsed['version'], 3)
        self.assertEqual(parsed['fetch_count'], 7)
        self.assertEqual(parsed['frecency'], 100)
        self.assertEqual(parsed['last_fetched'], int(
            datetime.datetime(2024, 1, 15, 12, 0, 0,
                              tzinfo=datetime.timezone.utc).timestamp()))
        self.assertEqual(parsed['last_modified'], parsed['last_fetched'] - 60)
        self.assertEqual(parsed['expiration'],
                         parsed['last_fetched'] + 86400)

    def test_parse_entry_extracts_url_from_key(self):
        entry_path = os.path.join(
            CACHE_DIR, 'FIXTUREENTRY00000000000000000000FIXTURE0')
        parsed = Firefox._parse_cache2_entry(entry_path)
        self.assertEqual(
            parsed['url'],
            'https://en.wikipedia.org/wiki/Computer_forensics')

    def test_parse_entry_decodes_response_head(self):
        entry_path = os.path.join(
            CACHE_DIR, 'FIXTUREENTRY00000000000000000000FIXTURE0')
        parsed = Firefox._parse_cache2_entry(entry_path)

        self.assertEqual(parsed['status_line'], 'HTTP/2 200 OK')
        self.assertEqual(parsed['headers']['content-type'],
                         'text/html; charset=UTF-8')
        self.assertEqual(parsed['headers']['etag'], '"fixture-etag"')
        self.assertEqual(parsed['elements']['request-method'], 'GET')

    def test_parse_entry_rejects_tiny_files(self):
        tiny = os.path.join(CACHE_DIR, 'tiny.bin')
        with open(tiny, 'wb') as f:
            f.write(b'\x00' * 20)
        try:
            self.assertIsNone(Firefox._parse_cache2_entry(tiny))
        finally:
            os.remove(tiny)

    def test_get_cache_emits_cacheitem(self):
        ff = _make_firefox()
        reported = ff.get_cache(CACHE_DIR)

        self.assertEqual(reported.count, 1)
        self.assertFalse(reported.is_partial)
        item = ff.parsed_artifacts[0]
        self.assertEqual(item.row_type, 'cache')
        self.assertEqual(item.url,
                         'https://en.wikipedia.org/wiki/Computer_forensics')
        self.assertIn('text/html', item.data_summary)
        self.assertEqual(item.etag, '"fixture-etag"')
        self.assertEqual(item.last_modified, 'Mon, 15 Jan 2024 11:00:00 GMT')


class TestCacheSourceItem(unittest.TestCase):
    """A cache inside the profile is named relative to it; any other keeps its full path.

    The check was a string prefix, so a cache in a sibling directory whose name starts
    with the profile's (abc.default-backup beside abc.default) counted as inside, and its
    source_item became ..\\abc.default-backup\\... (#432)."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)
        self.profile = os.path.join(self.root, 'abc.default')
        os.makedirs(self.profile)

    def source_item(self, entries_dir):
        os.makedirs(entries_dir)
        shutil.copy(os.path.join(CACHE_DIR, 'FIXTUREENTRY00000000000000000000FIXTURE0'),
                    entries_dir)
        ff = Firefox(self.profile, no_copy=True, temp_dir=None, timezone=datetime.timezone.utc)
        ff.parsed_artifacts = []
        # The paths the browser builds, from profile_path or cache_path, are in the
        # extended-length form on Windows.
        ff.get_cache(utils.long_path(entries_dir))
        return ff.parsed_artifacts[0].source_item

    def test_a_cache_inside_the_profile_is_relative(self):
        entries = os.path.join(self.profile, 'cache2', 'entries')
        self.assertEqual(os.path.join('cache2', 'entries'), self.source_item(entries))

    def test_a_cache_in_a_sibling_with_the_profiles_name_as_prefix_keeps_its_full_path(self):
        entries = os.path.join(self.root, 'abc.default-backup', 'cache2', 'entries')
        self.assertEqual(utils.long_path(entries), self.source_item(entries))

    def test_a_relative_cache_path_outside_the_profile_is_made_absolute(self):
        entries = os.path.join(self.root, 'export', 'cache2', 'entries')
        os.makedirs(entries)
        shutil.copy(os.path.join(CACHE_DIR, 'FIXTUREENTRY00000000000000000000FIXTURE0'), entries)
        ff = Firefox(self.profile, no_copy=True, temp_dir=None, timezone=datetime.timezone.utc)
        ff.parsed_artifacts = []
        old_cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, old_cwd)
        ff.get_cache(os.path.join('export', 'cache2', 'entries'))
        # Expected from the working directory as the OS reports it, as abspath() does:
        # on macOS the temp folder /var/... is a symlink, and that reads /private/var/...
        expected = os.path.join(os.getcwd(), 'export', 'cache2', 'entries')
        self.assertEqual(expected, ff.parsed_artifacts[0].source_item)

    def test_a_cache_elsewhere_keeps_its_full_path(self):
        entries = os.path.join(self.root, 'Cache', 'abc.default', 'cache2', 'entries')
        self.assertEqual(utils.long_path(entries), self.source_item(entries))


if __name__ == '__main__':
    unittest.main()
