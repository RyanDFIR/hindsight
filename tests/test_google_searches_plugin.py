import types
import unittest

from pyhindsight.browsers.webbrowser import WebBrowser
from pyhindsight.plugins import google_searches

SEARCH_URL = ('https://www.google.com/search?q=poker+for+money&oq=po&aqs=chrome.0.69i57j0l7.1234j0j7'
              '&sourceid=chrome&ie=UTF-8')


def shortcut(url, text='po'):
    return WebBrowser.OmniboxShortcutItem(
        'profile', None, text, 'poker for money', url, match_type='search-history', number_of_hits=2)


class TestGoogleSearchesPlugin(unittest.TestCase):

    def run_plugin(self, items):
        google_searches.plugin(types.SimpleNamespace(parsed_artifacts=items))

    def test_shortcut_search_url_is_interpreted(self):
        item = shortcut(SEARCH_URL)
        self.run_plugin([item])
        self.assertEqual(
            item.interpretation,
            'Searched for "poker for money" [ Typed "po" before clicking on a suggestion | Using chrome ]')

    def test_url_rows_are_still_interpreted(self):
        item = WebBrowser.URLItem('profile', 1, SEARCH_URL, 'title', None, None, 1, 0, 0, 1, False, None)
        self.run_plugin([item])
        self.assertTrue(item.interpretation.startswith('Searched for "poker for money"'))

    def test_favicon_rows_are_not_called_searches(self):
        # An icon stored for a results page doesn't show the search was made.
        chrome = WebBrowser.FaviconPageItem('profile', SEARCH_URL)
        # Firefox's favicon rows are URLItems with their own interpretation, which is kept.
        firefox = WebBrowser.URLItem('profile', 1, SEARCH_URL, 'title', None, None, 1, 0, 0, 1, False, None)
        firefox.row_type = 'url (from favicons)'
        firefox.interpretation = 'from the parser'
        self.run_plugin([chrome, firefox])
        self.assertIsNone(chrome.interpretation)
        self.assertEqual('from the parser', firefox.interpretation)
        self.assertEqual(0, google_searches.parsedItems)

    def test_shortcut_without_a_url_or_to_another_site_is_skipped(self):
        no_url = shortcut(None)
        other_site = shortcut('https://mail.google.com/')
        self.run_plugin([no_url, other_site])
        self.assertIsNone(no_url.interpretation)
        self.assertIsNone(other_site.interpretation)

    def test_suggestion_index_past_the_ordinals_does_not_stop_the_plugin(self):
        # aq=9 would be a tenth suggestion; there is no ordinal for it.
        tenth = shortcut('https://www.google.com/search?q=poker&oq=po&aq=9')
        later = shortcut(SEARCH_URL)
        self.run_plugin([tenth, later])
        self.assertEqual(tenth.interpretation,
                         'Searched for "poker" [ Typed "po" before clicking on a suggestion]')
        self.assertTrue(later.interpretation.startswith('Searched for "poker for money"'))

    def test_non_text_url_is_skipped(self):
        # A damaged database can hold a number where the URL should be.
        numeric = shortcut(12345)
        later = shortcut(SEARCH_URL)
        self.run_plugin([numeric, later])
        self.assertIsNone(numeric.interpretation)
        self.assertTrue(later.interpretation.startswith('Searched for "poker for money"'))


if __name__ == '__main__':
    unittest.main()
