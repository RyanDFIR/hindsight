import datetime
import json
import os
import shutil
import tempfile
import unittest

from pyhindsight.analysis import AnalysisSession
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

    def test_empty_values_pass_through(self):
        self.assertIsNone(normalize_profile_path(None))
        self.assertEqual('', normalize_profile_path(''))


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

    def test_the_input_path_fallback_is_normalized_too(self):
        empty = os.path.join(self.root, 'empty')
        os.makedirs(empty)
        session = AnalysisSession()
        found = session.find_browser_profiles(empty.replace('\\', '/') + '/', warn=False)
        self.assertTrue(session.used_input_path_as_profile)
        self.assertEqual([normalize_profile_path(empty)], found)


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


if __name__ == '__main__':
    unittest.main()
