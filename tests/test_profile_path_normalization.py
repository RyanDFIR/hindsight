import datetime
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from pyhindsight import analysis
from pyhindsight.analysis import AnalysisSession
from pyhindsight.browsers.firefox import Firefox
from pyhindsight.utils import normalize_profile_path

UTC = datetime.timezone.utc
FIXTURE_DIR = os.path.join('tests', 'fixtures', 'firefox')


class TestNormalizeProfilePath(unittest.TestCase):
    """One profile has one spelling, however Hindsight was pointed at it."""

    def test_spellings_of_one_directory_agree(self):
        here = os.path.abspath(FIXTURE_DIR)
        spellings = [
            FIXTURE_DIR,
            FIXTURE_DIR + os.sep,
            FIXTURE_DIR.replace(os.sep, '/'),
            FIXTURE_DIR.replace(os.sep, '/') + '/',
            os.path.join(FIXTURE_DIR, '.', '..', 'firefox'),
            here,
        ]
        for spelling in spellings:
            with self.subTest(spelling=spelling):
                self.assertEqual(here[0].upper() + here[1:] if os.name == 'nt' else here,
                                 normalize_profile_path(spelling))

    def test_result_is_absolute_with_no_trailing_separator(self):
        result = normalize_profile_path(FIXTURE_DIR + '/')
        self.assertTrue(os.path.isabs(result))
        self.assertFalse(result.endswith(('/', '\\')))

    @unittest.skipUnless(os.name == 'nt', 'drive letters and backslashes are Windows')
    def test_windows_spellings(self):
        expected = 'D:\\cases\\2025.06.25\\Default'
        for spelling in ('D:\\cases\\2025.06.25\\Default', 'D:/cases/2025.06.25/Default',
                         'd:/cases/2025.06.25/Default/', 'd:\\cases\\2025.06.25\\Default\\'):
            with self.subTest(spelling=spelling):
                self.assertEqual(expected, normalize_profile_path(spelling))

    @unittest.skipUnless(os.name == 'nt', 'extended-length paths are Windows')
    def test_extended_length_and_device_paths_are_left_alone(self):
        for path in ('\\\\?\\C:\\cases\\Default',
                     '\\\\.\\GLOBALROOT\\Device\\HarddiskVolumeShadowCopy1\\Users'):
            with self.subTest(path=path):
                self.assertEqual(path, normalize_profile_path(path))

    @unittest.skipUnless(os.name == 'posix', 'POSIX resolves .. through symbolic links')
    def test_dotdot_after_a_symlink_names_the_directory_the_filesystem_selects(self):
        # /cases/link -> /evidence/UserData/subdir, so /cases/link/../Default is
        # /evidence/UserData/Default, not the /cases/Default that lexical collapsing gives.
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        user_data = os.path.join(root, 'evidence', 'UserData')
        os.makedirs(os.path.join(user_data, 'subdir'))
        os.makedirs(os.path.join(user_data, 'Default'))
        os.makedirs(os.path.join(root, 'cases'))
        os.symlink(os.path.join(user_data, 'subdir'), os.path.join(root, 'cases', 'link'))

        result = normalize_profile_path(os.path.join(root, 'cases', 'link', '..', 'Default'))
        self.assertEqual(os.path.realpath(os.path.join(user_data, 'Default')), result)

    @unittest.skipUnless(os.name == 'posix', 'POSIX resolves .. through symbolic links')
    def test_a_symlink_after_the_last_dotdot_keeps_its_name(self):
        root = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        os.makedirs(os.path.join(root, 'evidence', 'Default'))
        os.makedirs(os.path.join(root, 'cases'))
        os.symlink(os.path.join(root, 'evidence'), os.path.join(root, 'cases', 'mounted'))

        result = normalize_profile_path(
            os.path.join(root, 'cases', '..', 'cases', 'mounted', 'Default'))
        self.assertEqual(os.path.join(root, 'cases', 'mounted', 'Default'), result)

    def test_empty_values_pass_through(self):
        self.assertIsNone(normalize_profile_path(None))
        self.assertEqual('', normalize_profile_path(''))

    @unittest.skipIf(os.name == 'nt', 'the working directory is only asked for on POSIX')
    def test_an_absolute_path_needs_no_working_directory(self):
        # A deleted working directory makes os.getcwd() raise. An absolute path does
        # not depend on it, so normalizing one must not ask for it.
        with mock.patch('os.getcwd', side_effect=FileNotFoundError('cwd deleted')):
            self.assertEqual('/evidence/Default', normalize_profile_path('/evidence/Default'))
            self.assertEqual('/evidence/Default',
                             normalize_profile_path('/evidence/./Default/'))


class TestDiscoveryNormalizes(unittest.TestCase):
    """Profile paths are normalized before the detection map is keyed by them."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        profile = os.path.join(self.root, 'User Data', 'Default')
        os.makedirs(profile)
        open(os.path.join(profile, 'History'), 'wb').close()
        self.expected = normalize_profile_path(profile)

    def test_every_spelling_of_the_input_finds_the_same_profile(self):
        forward = self.root.replace('\\', '/')
        for spelling in (self.root, forward, forward + '/', self.root + os.sep):
            with self.subTest(spelling=spelling):
                session = AnalysisSession()
                found = session.find_browser_profiles(spelling, warn=False)
                self.assertEqual([self.expected], found)
                self.assertEqual({self.expected: 'Chrome'}, session.detected_profile_families)

    @unittest.skipUnless(os.name == 'posix', 'POSIX resolves .. through symbolic links')
    def test_discovery_parses_the_directory_the_input_names(self):
        # The input passes the existence check as given; discovery must then list that
        # same directory, not the one lexical collapsing of .. would name.
        link_parent = os.path.join(self.root, 'cases')
        os.makedirs(link_parent)
        os.symlink(os.path.join(self.root, 'User Data', 'Default'),
                   os.path.join(link_parent, 'link'))
        given = os.path.join(link_parent, 'link', '..')
        session = AnalysisSession()
        found = session.find_browser_profiles(given, warn=False)
        self.assertFalse(session.used_input_path_as_profile)
        self.assertEqual([os.path.realpath(self.expected)], found)

    def test_the_input_path_fallback_is_normalized_too(self):
        empty = os.path.join(self.root, 'empty')
        os.makedirs(empty)
        session = AnalysisSession()
        found = session.find_browser_profiles(empty.replace('\\', '/') + '/', warn=False)
        self.assertTrue(session.used_input_path_as_profile)
        self.assertEqual([normalize_profile_path(empty)], found)


class TestCachePathIsNormalized(unittest.TestCase):
    """A separate cache directory (-c) is spelled the way profile paths are.

    It reached the parsers as typed, so records read from it could still carry / and \\
    mixed after the profile path itself was normalized.
    """

    def _run(self, cache_path, **kwargs):
        """Run the Firefox fixture, returning the session and the cache_path the parser got."""
        temp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, temp, ignore_errors=True)
        session = AnalysisSession(input_path=FIXTURE_DIR, cache_path=cache_path, no_copy=True,
                                  temp_dir=temp, timezone=UTC, **kwargs)
        received = []
        real_firefox = analysis.Firefox

        def capture(*args, **kw):
            received.append(kw.get('cache_path'))
            return real_firefox(*args, **kw)

        with mock.patch.object(analysis, 'Firefox', side_effect=capture):
            ok = session.run()
        return session, ok, received

    def test_the_parser_gets_the_normalized_cache_path(self):
        typed = FIXTURE_DIR.replace(os.sep, '/') + '/'
        _, ok, received = self._run(typed)
        self.assertTrue(ok)
        self.assertEqual([normalize_profile_path(FIXTURE_DIR)], received)

    def test_the_configured_cache_path_is_left_as_given(self):
        # A run refused after normalizing (here, an unknown -b) must not leave a
        # rewritten path behind for a retry of the same session to pick up.
        typed = FIXTURE_DIR.replace(os.sep, '/') + '/'
        session, ok, received = self._run(typed, browser_type='netscape')
        self.assertFalse(ok)
        self.assertEqual([], received)
        self.assertEqual(typed, session.cache_path)

        session.browser_type = None
        self.assertTrue(session.run())
        self.assertEqual(typed, session.cache_path)

    def test_no_cache_path_stays_none(self):
        session, ok, received = self._run(None)
        self.assertTrue(ok)
        self.assertEqual([None], received)
        self.assertIsNone(session.cache_path)

    @unittest.skipUnless(os.name == 'posix', 'POSIX resolves .. through the filesystem')
    def test_a_cache_path_that_does_not_resolve_is_not_redirected(self):
        # /x/missing/../cache does not resolve, so it must not become an existing /x/cache
        # that Firefox would then accept as the explicit cache.
        root = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        os.makedirs(os.path.join(root, 'cache'))
        typed = os.path.join(root, 'missing', '..', 'cache')

        result = normalize_profile_path(typed)
        self.assertEqual(typed, result)
        self.assertFalse(os.path.isdir(result))

    @unittest.skipUnless(os.name == 'posix', 'POSIX resolves .. through the filesystem')
    def test_a_cache_path_through_a_regular_file_is_not_redirected(self):
        # /x/file/../cache does not resolve either: the OS refuses to go up from a regular
        # file (ENOTDIR). It must not become the existing /x/cache.
        root = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        os.makedirs(os.path.join(root, 'cache'))
        open(os.path.join(root, 'file'), 'wb').close()
        typed = os.path.join(root, 'file', '..', 'cache')

        result = normalize_profile_path(typed)
        self.assertEqual(typed, result)
        self.assertFalse(os.path.isdir(result))


class TestRecordsCarryTheNormalizedProfile(unittest.TestCase):
    """The profile on each record no longer depends on how the input was typed."""

    def test_a_relative_forward_slashed_input_gives_one_absolute_profile(self):
        temp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, temp, ignore_errors=True)
        session = AnalysisSession(input_path=FIXTURE_DIR.replace(os.sep, '/') + '/',
                                  no_copy=True, temp_dir=temp, timezone=UTC)
        self.assertTrue(session.run())
        out = os.path.join(temp, 'out.jsonl')
        session.generate_jsonl(out)
        with open(out, encoding='utf-8') as f:
            profiles = {json.loads(line).get('profile') for line in f if line.strip()}
        profiles.discard(None)  # preference records carry no profile
        self.assertEqual({normalize_profile_path(FIXTURE_DIR)}, profiles)


class TestBrowsersConstructedDirectly(unittest.TestCase):
    """A browser built without AnalysisSession normalizes its own paths.

    Discovery normalizes the profile for a session run, but a library caller can
    construct a browser itself and call process(). Its records should carry the same
    absolute profile and source_path a session run gives them.
    """

    def _process(self, profile, cache_path=None):
        browser = Firefox(profile, cache_path=cache_path, no_copy=True, temp_dir=None,
                          timezone=UTC)
        browser.process()
        return browser

    def test_a_relative_profile_gives_absolute_paths_on_every_record(self):
        browser = self._process(FIXTURE_DIR.replace(os.sep, '/') + '/')
        expected = normalize_profile_path(FIXTURE_DIR)
        self.assertEqual(expected, browser.display_profile_path)
        records = list(browser.parsed_artifacts) + list(browser.parsed_storage)
        self.assertTrue(records)
        for record in records:
            with self.subTest(row_type=record.row_type):
                self.assertEqual(expected, record.profile)
                source_path = getattr(record, 'source_path', None)
                if source_path:
                    self.assertTrue(os.path.isabs(source_path), source_path)
                    self.assertTrue(source_path.startswith(expected + os.sep), source_path)

    def test_the_cache_path_is_normalized_too(self):
        browser = Firefox(FIXTURE_DIR, cache_path=FIXTURE_DIR + os.sep, no_copy=True,
                          temp_dir=None, timezone=UTC)
        self.assertEqual(normalize_profile_path(FIXTURE_DIR), browser.display_cache_path)

    def test_an_already_normalized_profile_is_unchanged(self):
        expected = normalize_profile_path(FIXTURE_DIR)
        browser = Firefox(expected, no_copy=True, temp_dir=None, timezone=UTC)
        self.assertEqual(expected, browser.display_profile_path)


if __name__ == '__main__':
    unittest.main()
