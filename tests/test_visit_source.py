import unittest

from pyhindsight.browsers.chrome import Chrome


def decode(source, browser_name=None, versions=None):
    item = Chrome.URLItem('Default', 1, 'https://example.com/', 'Example', None, None, 1, 0, 0, 0, 0, None,
                          visit_source=source)
    item.decode_source(browser_name, versions)
    return item.visit_source


class TestDecodeVisitSource(unittest.TestCase):
    """Visit sources 6 and 7 were Edge imports before Chromium took the numbers in Chrome 140 (#365)."""

    def test_chrome_gets_chromium_meanings(self):
        self.assertEqual(decode(6, 'Chrome', [140, 141]), 'Added by Browser Agent')
        self.assertEqual(decode(7, 'Chrome', [140, 141]), 'OS Migration (Imported)')
        self.assertEqual(decode(6, 'Brave', [145]), 'Added by Browser Agent')

    def test_edge_before_140_gets_edge_meanings(self):
        self.assertEqual(decode(6, 'Edge', [84, 85]), 'Chrome/Edge (Imported)')
        self.assertEqual(decode(7, 'Edge', [84, 85]), 'EdgeHTML (Imported)')

    def test_edge_that_could_be_140_or_later_gets_both(self):
        both = '[Ambiguous 6: Chrome/Edge (Imported) (Edge before 140) or Added by Browser Agent (Chromium 140+)]'
        self.assertEqual(decode(6, 'Edge', [138, 139, 140]), both)
        self.assertEqual(decode(6, 'Edge', [150]), both)
        self.assertEqual(decode(6, 'Edge', []), both)
        self.assertEqual(decode(6, 'Edge', None), both)

    def test_other_values_are_unchanged(self):
        self.assertEqual(decode(0, 'Edge', [150]), 'Synced')
        self.assertEqual(decode(None, 'Chrome', [100]), 'Local')
        self.assertEqual(decode(99, 'Chrome', [100]), 99)


if __name__ == '__main__':
    unittest.main()
