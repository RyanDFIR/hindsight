import json
import os
import shutil
import sqlite3
import tempfile
import unittest

from pyhindsight.browsers.chrome import Chrome
from pyhindsight.browsers.browsing_topics_taxonomy import TOPIC_NAMES

# A 32-byte key standing in for the profile's hex_encoded_hmac_key.
HMAC_KEY = bytes(range(32))


class TestTopicsHashes(unittest.TestCase):

    def test_main_frame_host_hash_matches_a_value_chrome_wrote(self):
        # From browsing_topics_api_usages in bf4sa_2026_bob-2/Default/BrowsingTopicsSiteData:
        # a row whose host, www.rei.com, also appears in that profile's cookies. Chrome
        # wrote this value, so it pins the prefix, the 8-byte truncation, and the byte order.
        self.assertEqual(Chrome.topics_main_frame_host_hash('www.rei.com'), 8473056967488085701)

    def test_taxonomy_names(self):
        self.assertEqual(TOPIC_NAMES[1], 'Arts & Entertainment')
        self.assertEqual(TOPIC_NAMES[243], 'News')          # taxonomy 1 range
        self.assertEqual(TOPIC_NAMES[350], 'Celebrities & Entertainment News')  # added in 2
        self.assertEqual(set(TOPIC_NAMES), set(range(1, 630)))


class TestBrowsingTopicsParsers(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.chrome = Chrome(self.tmp, version=[130], no_copy=True)
        # Hosts the profile shows elsewhere; the parsers recover hashed hosts from these.
        for i, url in enumerate(('https://www.shop.example/cart', 'https://cdn.ads.example/x.js')):
            self.chrome.parsed_artifacts.append(
                Chrome.URLItem(self.tmp, i, url, 'title', None, None, 1, 0, 0, 0, 0, 0))

        self.caller_hash = Chrome.topics_context_domain_hash(HMAC_KEY, 'social.example')
        # Not in the database's own lookup table; only the HMAC key can name it.
        self.unlisted_caller_hash = Chrome.topics_context_domain_hash(HMAC_KEY, 'ads.example')

        con = sqlite3.connect(os.path.join(self.tmp, 'BrowsingTopicsSiteData'))
        con.executescript('''
            CREATE TABLE browsing_topics_api_usages(
                hashed_context_domain INTEGER NOT NULL, hashed_main_frame_host INTEGER NOT NULL,
                last_usage_time INTEGER NOT NULL,
                PRIMARY KEY (hashed_context_domain, hashed_main_frame_host));
            CREATE TABLE browsing_topics_api_hashed_to_unhashed_domain(
                hashed_context_domain INTEGER PRIMARY KEY, context_domain TEXT NOT NULL);
        ''')
        con.execute('INSERT INTO browsing_topics_api_hashed_to_unhashed_domain VALUES (?, ?)',
                    (self.caller_hash, 'social.example'))
        con.executemany('INSERT INTO browsing_topics_api_usages VALUES (?, ?, ?)', [
            (self.caller_hash, Chrome.topics_main_frame_host_hash('www.shop.example'), 13394575556556171),
            (self.caller_hash, Chrome.topics_main_frame_host_hash('gone.example'), 13394575556556172),
            (self.unlisted_caller_hash, Chrome.topics_main_frame_host_hash('www.shop.example'), 13394575556556173),
        ])
        con.commit()
        con.close()

        state = {
            'hex_encoded_hmac_key': HMAC_KEY.hex(),
            'next_scheduled_calculation_time': '13395866739029846',
            'epochs': [
                {'calculation_time': '13393959548207992', 'taxonomy_version': 0, 'model_version': '0',
                 'config_version': 0, 'padded_top_topics_start_index': 0,
                 'top_topics_and_observing_domains': []},
                {'calculation_time': '13394575556556171', 'taxonomy_version': 2, 'model_version': '5',
                 'config_version': 2, 'padded_top_topics_start_index': 2,
                 'top_topics_and_observing_domains': [
                     {'topic': 23, 'hashed_domains': [str(self.caller_hash), str(self.unlisted_caller_hash)]},
                     {'topic': 243, 'hashed_domains': []},
                     {'topic': 391, 'hashed_domains': []},
                 ]},
            ],
        }
        with open(os.path.join(self.tmp, 'BrowsingTopicsState'), 'w', encoding='utf-8') as f:
            json.dump(state, f)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def _rows(self, row_type):
        return [item for item in self.chrome.parsed_artifacts if item.row_type == row_type]

    def test_usage_rows(self):
        count = self.chrome.get_browsing_topics(self.tmp, 'BrowsingTopicsSiteData')
        self.assertEqual(count, 3)
        rows = sorted(self._rows('site setting (browsing topics)'), key=lambda r: r.timestamp)

        self.assertEqual(rows[0].url, 'www.shop.example')
        self.assertTrue(rows[0].value.startswith('Called by social.example;'))
        self.assertEqual(rows[0].key, 'Topics API call')
        self.assertEqual(rows[0].timestamp.year, 2025)

        # A host that appears nowhere else in the profile keeps its hash.
        gone = Chrome.topics_main_frame_host_hash('gone.example')
        self.assertEqual(rows[1].url, f'Hashed main frame host: {gone}')

        # A caller missing from the lookup table is named through the HMAC key, trying
        # parent domains of the profile's hosts (cdn.ads.example -> ads.example).
        self.assertTrue(rows[2].value.startswith('Called by ads.example;'))

    def test_usage_caller_unresolved_without_key(self):
        os.remove(os.path.join(self.tmp, 'BrowsingTopicsState'))
        self.chrome.get_browsing_topics(self.tmp, 'BrowsingTopicsSiteData')
        values = [r.value for r in self._rows('site setting (browsing topics)')]
        self.assertIn(f'Called by unresolved context domain (hash {self.unlisted_caller_hash}); '
                      f'main frame host hash {Chrome.topics_main_frame_host_hash("www.shop.example")}',
                      values)

    def test_epoch_rows(self):
        result = self.chrome.get_browsing_topics_epochs(self.tmp, 'BrowsingTopicsState')
        self.assertEqual((result.count, result.unparsed_sources, result.unparsed_records), (4, 0, 0))
        rows = self._rows('site setting (browsing topics epoch)')
        by_key = {r.key: r for r in rows}

        self.assertEqual(by_key['No topics calculated'].value, 'taxonomy v0, model v0')
        self.assertEqual(
            by_key['Topic 23: Music & Audio'].value,
            'Calculated from browsing; observed by: social.example, ads.example; taxonomy v2, model v5')
        self.assertEqual(by_key['Topic 243: News'].value,
                         'Calculated from browsing; observed by: none recorded; taxonomy v2, model v5')
        # Index 2 and later are padding.
        self.assertTrue(by_key[f'Topic 391: {TOPIC_NAMES[391]}'].value.startswith('Random padding'))
        # The key itself never reaches the output.
        self.assertFalse(any(HMAC_KEY.hex() in (r.value or '') for r in rows))

    def test_unreadable_state_is_a_failed_artifact(self):
        with open(os.path.join(self.tmp, 'BrowsingTopicsState'), 'w', encoding='utf-8') as f:
            f.write('{not json')
        self.assertIsNone(self.chrome.get_browsing_topics_epochs(self.tmp, 'BrowsingTopicsState'))


if __name__ == '__main__':
    unittest.main()
