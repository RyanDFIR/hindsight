"""The version a run reports, per profile and for the whole session.

Chrome's and Firefox's `version` hold browser versions. Safari's holds a database schema
version (PRAGMA user_version), and so does that of a Firefox profile too old to place. The
two must not be merged into one range, and a schema version must not be written as though
it were a browser version ("vplaces schema v10").
"""

import types
import unittest

from pyhindsight.analysis import AnalysisSession
from pyhindsight.browsers.chrome import Chrome
from pyhindsight.browsers.firefox import Firefox
from pyhindsight.browsers.safari import Safari


def finished(browser_class, name, versions, display, is_browser_version=None):
    if is_browser_version is None:
        is_browser_version = browser_class.version_is_browser_version
    return types.SimpleNamespace(
        browser_name=name, version=versions, display_version=display,
        version_is_browser_version=is_browser_version)


def chrome(versions, display, name='Chrome'):
    return finished(Chrome, name, versions, display)


def firefox(version):
    return finished(Firefox, 'Firefox', [version], version)


def unplaced_firefox(schema):
    return finished(Firefox, 'Firefox', [], f'places schema v{schema}', is_browser_version=False)


def safari(schema):
    return finished(Safari, 'Safari', [schema], f'History.db schema v{schema}')


def session_version(*profiles):
    session = AnalysisSession()
    for number, profile in enumerate(profiles):
        session.absorb_browser_analysis(f'profile{number}', profile)
    session.generate_display_version()
    return session


class TestSessionVersion(unittest.TestCase):

    def test_chrome_and_firefox_are_named_separately(self):
        # magnet.ctf_2018's maxpowers folder: this used to read '41-65'.
        session = session_version(chrome([63, 64, 65], '63-65'), firefox(59))
        self.assertEqual('Chrome 63-65; Firefox 59', session.display_version)

    def test_a_schema_version_stays_out_of_the_browser_versions(self):
        session = session_version(chrome([120], 120), safari(15))
        self.assertEqual([120], session.version)
        self.assertEqual('Chrome 120; Safari History.db schema v15', session.display_version)

    def test_a_firefox_too_old_to_place_keeps_its_schema_label(self):
        self.assertEqual('Firefox places schema v10', session_version(unplaced_firefox(10)).display_version)

    def test_profiles_of_one_browser_merge_into_one_range(self):
        session = session_version(chrome([63, 64, 65], '63-65'), chrome([120], 120))
        self.assertEqual('Chrome 63-120', session.display_version)

    def test_one_chrome_version(self):
        self.assertEqual('Chrome 120', session_version(chrome([120], 120)).display_version)

    def test_chromium_browsers_are_named_by_their_own_name(self):
        session = session_version(chrome([120], 120), chrome([118, 119], '118-119', name='Edge'))
        self.assertEqual('Chrome 120; Edge 118-119', session.display_version)

    def test_two_schema_labels_are_both_listed(self):
        session = session_version(safari(13), safari(15), safari(13))
        self.assertEqual('Safari History.db schema v13, History.db schema v15', session.display_version)

    def test_a_profile_with_no_version_says_so(self):
        session = session_version(finished(Firefox, 'Firefox', [], None))
        self.assertEqual('Firefox version unknown', session.display_version)

    def test_no_profiles(self):
        self.assertEqual('None', session_version().display_version)


class TestProfileVersion(unittest.TestCase):

    @staticmethod
    def browser(browser_class, name, display):
        browser = browser_class.__new__(browser_class)
        browser.browser_name = name
        browser.display_version = display
        return browser

    def test_a_browser_version_gets_a_v(self):
        self.assertEqual('Chrome v120', self.browser(Chrome, 'Chrome', 120).browser_and_version())
        self.assertEqual('Chrome v63-65', self.browser(Chrome, 'Chrome', '63-65').browser_and_version())
        self.assertEqual('Firefox v59', self.browser(Firefox, 'Firefox', 59).browser_and_version())

    def test_a_schema_version_is_not_written_as_a_browser_version(self):
        self.assertEqual('Safari, History.db schema v15',
                         self.browser(Safari, 'Safari', 'History.db schema v15').browser_and_version())

    def test_an_unknown_version(self):
        self.assertEqual('Chrome, version unknown', self.browser(Chrome, 'Chrome', None).browser_and_version())


if __name__ == '__main__':
    unittest.main()
