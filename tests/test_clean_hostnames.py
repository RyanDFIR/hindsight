import unittest

from pyhindsight.browsers.chrome import Chrome


class TestCleanHostnames(unittest.TestCase):
    """get_clean_hostnames feeds hash recovery for HSTS, Site Characteristics and Topics."""

    def hostnames(self, *urls):
        chrome = Chrome('profile', version=[130], no_copy=True)
        for url in urls:
            chrome.parsed_artifacts.append(
                Chrome.CookieItem('profile', url, '/', 'n', 'v', None, None, 0, 0))
        return chrome.get_clean_hostnames()

    def test_host_only_cookie_host_key(self):
        # A host-only cookie's host_key has no scheme and no leading dot. urllib reads
        # it as a path, so it used to be dropped.
        self.assertEqual(self.hostnames('www.rei.com'), {'www.rei.com'})

    def test_existing_forms_unchanged(self):
        self.assertEqual(
            self.hostnames('.example.com', 'https://[*.]a.example', 'https://b.example/path',
                           'https://[*.]lnkd.in,https://[*.]linkedin.com'),
            {'example.com', 'a.example', 'b.example', 'lnkd.in', 'linkedin.com'})

    def test_a_cookie_host_and_path(self):
        self.assertEqual(self.hostnames('.a.example/', 'b.example/path', 'c.example/x:y,z', 'localhost'),
                         {'a.example', 'b.example', 'c.example', 'localhost'})

    def test_commas_in_a_url(self):
        # The pieces after a comma were read as hosts, or logged as errors for their brackets.
        with self.assertNoLogs('pyhindsight', 'WARNING'):
            self.assertEqual(
                self.hostnames('https://a.example/?ids=1,sy4z,x.5,.7&u=%22b%22:[c],d%5D',
                               'https://b.example/r?a=1,https://c.example/', 'https://d.example:443,*'),
                {'a.example', 'b.example', 'c.example', 'd.example'})

    def test_a_key_that_is_not_a_url(self):
        self.assertEqual(self.hostnames('Microsoft Basic Render Driver (0x0000008C) Direct3D11 vs_5_0, D3D11'), set())

    def test_values_that_are_not_hosts(self):
        self.assertEqual(self.hostnames('about:blank', 'file:///C:/x.pdf', '/relative/path', ''), set())


if __name__ == '__main__':
    unittest.main()
