import types
import unittest
import urllib.error
from unittest import mock

from pyhindsight.analysis import AnalysisSession
from pyhindsight.browsers.chrome import Chrome
from tests.test_kg_lookup_retry import KEY, FakeApi, browser, http_error


def lookup(chrome, api):
    with mock.patch.object(Chrome, 'KG_RETRY_DELAYS', (0, 0)), \
            mock.patch('urllib.request.urlopen', api), \
            mock.patch('pyhindsight.browsers.chrome.log'):
        chrome.resolve_kg_entities(KEY)


def finished_profile(sent, resolved):
    return types.SimpleNamespace(display_version='120', kg_ids_sent=sent, kg_ids_resolved=resolved)


class TestKgLookupCounts(unittest.TestCase):
    """Each profile counts the IDs it sent to Google and the names that came back."""

    def test_every_id_asked_about_is_counted_as_sent(self):
        chrome = browser(60)
        reset = urllib.error.URLError('reset')
        lookup(chrome, FakeApi({1: reset, 2: reset, 3: reset}))  # batch 1 fails, 2 and 3 resolve
        self.assertEqual(60, chrome.kg_ids_sent)
        self.assertEqual(40, chrome.kg_ids_resolved)

    def test_batches_never_sent_are_not_counted(self):
        chrome = browser(60)
        lookup(chrome, FakeApi({1: http_error(403)}))
        self.assertEqual(20, chrome.kg_ids_sent)
        self.assertEqual(0, chrome.kg_ids_resolved)

    def test_ids_already_named_are_not_sent_again(self):
        chrome = browser(3)
        chrome.kg_entities['/m/0000'] = 'known'
        lookup(chrome, FakeApi())
        self.assertEqual(2, chrome.kg_ids_sent)
        self.assertEqual(2, chrome.kg_ids_resolved)

    def test_no_key_sends_nothing(self):
        chrome = browser(5)
        api = FakeApi()
        with mock.patch('urllib.request.urlopen', api), mock.patch('pyhindsight.browsers.chrome.log'):
            chrome.resolve_kg_entities(None)
        self.assertEqual([], api.requests)
        self.assertEqual(0, chrome.kg_ids_sent)


class TestKgSummaryLine(unittest.TestCase):
    """The run summary says when a run sent entity IDs to Google."""

    def test_no_line_when_nothing_was_sent(self):
        session = AnalysisSession()
        session.absorb_browser_analysis('p1', finished_profile(0, 0))
        self.assertIsNone(session.describe_kg_lookup())

    def test_profiles_are_added_up(self):
        session = AnalysisSession()
        session.absorb_browser_analysis('p1', finished_profile(690, 451))
        session.absorb_browser_analysis('p2', finished_profile(32, 27))
        self.assertEqual('Sent 722 entity ID(s) to Google (kgsearch.googleapis.com); 478 resolved',
                         session.describe_kg_lookup())

    def test_a_firefox_profile_adds_nothing(self):
        session = AnalysisSession()
        session.absorb_browser_analysis('ff', types.SimpleNamespace(display_version='115'))
        self.assertIsNone(session.describe_kg_lookup())


if __name__ == '__main__':
    unittest.main()
