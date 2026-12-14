import json
import unittest

from pyhindsight.analysis import HindsightEncoder
from pyhindsight.browsers.chrome import Chrome
from pyhindsight.browsers.firefox import Firefox


def encode(owner, origin):
    item = owner.LocalStorageItem(
        'p', origin, 'k', 'v', 1, 'Live', 'Local Storage/leveldb')
    return json.loads(json.dumps(item, cls=HindsightEncoder))


class TestLocalStorageUrl(unittest.TestCase):
    """A JSONL localStorage record's url is its origin, whole.

    The encoder sliced the origin from its second character, so
    "https://example.com" came out as "ttps://example.com".
    """

    def test_url_is_the_origin(self):
        for owner in (Chrome, Firefox):
            for origin in ('https://example.com', 'http://example.com:8080',
                           'chrome-extension://abcdefghijklmnop', 'http_example.com_0'):
                with self.subTest(browser=owner.__name__, origin=origin):
                    self.assertEqual(origin, encode(owner, origin)['url'])

    def test_missing_origin_stays_none(self):
        # A missing origin is not an empty one; the url should not claim a value was recorded.
        for owner in (Chrome, Firefox):
            with self.subTest(browser=owner.__name__):
                self.assertIsNone(encode(owner, None)['url'])


if __name__ == '__main__':
    unittest.main()
