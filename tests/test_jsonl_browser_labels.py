import datetime
import json
import os
import shutil
import tempfile
import unittest

from pyhindsight.analysis import AnalysisSession, HindsightEncoder
from pyhindsight.browsers.chrome import Chrome
from pyhindsight.browsers.firefox import Firefox
from pyhindsight.browsers.webbrowser import WebBrowser

UTC = datetime.timezone.utc
FIXTURE_DIR = os.path.join('tests', 'fixtures', 'firefox')

# Every record class Firefox defines for itself, with a row_type its encoder branch
# accepts. These are all the Firefox parser constructs.
FIREFOX_CLASSES = [
    ('URLItem', 'url'), ('BookmarkItem', 'bookmark'), ('BookmarkFolderItem', 'bookmark folder'),
    ('CookieItem', 'cookie (created)'), ('DownloadItem', 'download'), ('AutofillItem', 'autofill'),
    ('CacheItem', 'cache'), ('SiteSetting', 'site setting'), ('LoginItem', 'login'),
    ('BrowserExtension', 'extension'), ('SessionItem', 'session (navigation)'),
    ('LocalStorageItem', 'local storage'), ('IndexedDBItem', 'indexeddb'),
]


def encode(item):
    return json.loads(json.dumps(item, cls=HindsightEncoder))


def bare(owner, name, row_type):
    cls = getattr(owner, name)
    obj = cls.__new__(cls)  # only the fields matter to the encoder
    obj.__dict__.update(profile='p', row_type=row_type, url='https://example.com/',
                        key='k', value='v', state='Live', origin='_https://example.com',
                        timestamp=datetime.datetime(2024, 1, 15, tzinfo=UTC))
    if name == 'IndexedDBItem':
        obj.__dict__.update(_value_obj=None, _value_str='v')
    if name == 'BrowserExtension':
        obj.__dict__.update(ext_id='id@example')
    return obj


class TestRecordsAreNamedForTheirBrowser(unittest.TestCase):
    """data_type and source_long name the browser that made the record.

    They were Chrome's on every record, so a Firefox profile's history came out as
    chrome:history:page_visited from "Chrome History" and a mixed run could not be
    split by browser.
    """

    def test_firefox_records_use_the_firefox_namespace(self):
        for name, row_type in FIREFOX_CLASSES:
            with self.subTest(cls=name):
                record = encode(bare(Firefox, name, row_type))
                self.assertTrue(record['data_type'].startswith('firefox:'), record['data_type'])
                self.assertTrue(record['source_long'].startswith('Firefox '), record['source_long'])

    def test_the_rest_of_the_name_is_kept(self):
        self.assertEqual('firefox:cookie:entry',
                         encode(bare(Firefox, 'CookieItem', 'cookie (created)'))['data_type'])
        self.assertEqual('Firefox History',
                         encode(bare(Firefox, 'URLItem', 'url'))['source_long'])

    def test_chromium_records_are_unchanged(self):
        record = encode(bare(Chrome, 'URLItem', 'url'))
        self.assertEqual('chrome:history:page_visited', record['data_type'])
        self.assertEqual('Chrome History', record['source_long'])
        record = encode(bare(WebBrowser, 'CookieItem', 'cookie (created)'))
        self.assertEqual('chrome:cookie:entry', record['data_type'])
        self.assertEqual('Chrome Cookies', record['source_long'])

    def test_browser_family_is_not_written_as_a_field(self):
        self.assertNotIn('browser_family', encode(bare(Firefox, 'URLItem', 'url')))

    def test_source_short_stays_browser_independent(self):
        self.assertEqual('WEBHIST', encode(bare(Firefox, 'URLItem', 'url'))['source_short'])

    def test_preference_records_follow_their_group(self):
        session = AnalysisSession()
        session.preferences = [
            {'browser': 'Firefox', 'data': [{'group': 'g', 'name': 'services.sync.username',
                                             'value': 'x', 'description': None}]},
            {'browser': 'Chrome', 'data': [{'group': 'g', 'name': 'homepage',
                                            'value': 'y', 'description': None}]},
            # A group from before groups were tagged reads as Chrome, as it always did.
            {'data': [{'group': 'g', 'name': 'untagged', 'value': 'z', 'description': None}]},
        ]
        records = {r['name']: r for r in self._jsonl(session)}
        self.assertEqual('firefox:preferences:entry', records['services.sync.username']['data_type'])
        self.assertEqual('Firefox Preferences', records['services.sync.username']['source_long'])
        self.assertEqual('chrome:preferences:entry', records['homepage']['data_type'])
        self.assertEqual('chrome:preferences:entry', records['untagged']['data_type'])

    def _jsonl(self, session):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        path = os.path.join(directory, 'out.jsonl')
        session.generate_jsonl(path)
        with open(path, encoding='utf-8') as f:
            return [json.loads(line) for line in f if line.strip()]


class TestFirefoxProfileEndToEnd(unittest.TestCase):
    """A whole Firefox profile, parsed and written, carries no Chrome names."""

    def test_no_record_from_a_firefox_profile_is_named_chrome(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        session = AnalysisSession(input_path=FIXTURE_DIR, no_copy=True, temp_dir=directory,
                                  timezone=UTC)
        self.assertTrue(session.run())
        path = os.path.join(directory, 'out.jsonl')
        session.generate_jsonl(path)
        with open(path, encoding='utf-8') as f:
            records = [json.loads(line) for line in f if line.strip()]

        self.assertTrue(records)
        for record in records:
            with self.subTest(data_type=record.get('data_type')):
                self.assertFalse(record.get('data_type', '').startswith('chrome:'))
                self.assertFalse(record.get('source_long', '').startswith('Chrome'))
        self.assertTrue(any(r['data_type'].startswith('firefox:') for r in records))


if __name__ == '__main__':
    unittest.main()
