import json
import os
import shutil
import sqlite3
import tempfile
import unittest

from pyhindsight.analysis import HindsightEncoder
from pyhindsight.artifact_filter import ArtifactFilter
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

    def test_a_database_without_the_lookup_table(self):
        # Chrome added the table later. The HMAC key names a caller whose domain is in the profile.
        con = sqlite3.connect(os.path.join(self.tmp, 'BrowsingTopicsSiteData'))
        con.execute('DROP TABLE browsing_topics_api_hashed_to_unhashed_domain')
        con.commit()
        con.close()
        self.assertEqual(3, self.chrome.get_browsing_topics(self.tmp, 'BrowsingTopicsSiteData'))
        values = [r.value.split(';')[0] for r in self._rows('site setting (browsing topics)')]
        self.assertCountEqual(
            ['Called by ads.example'] + [f'Called by unresolved context domain (hash {self.caller_hash})'] * 2, values)

    def _set_first_calculation_time(self, value):
        path = os.path.join(self.tmp, 'BrowsingTopicsState')
        with open(path, encoding='utf-8') as f:
            state = json.load(f)
        state['epochs'][0]['calculation_time'] = value
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(state, f)

    def test_no_calculation_time(self):
        for value in ('0', None, 'x', 10 ** 30, float('inf')):
            with self.subTest(value=value):
                self.chrome.parsed_artifacts.clear()
                self._set_first_calculation_time(value)
                self.chrome.get_browsing_topics_epochs(self.tmp, 'BrowsingTopicsState')
                empty, = (r for r in self.chrome.parsed_artifacts if r.key == 'No topics calculated')
                self.assertIsNone(empty.timestamp)
                self.assertEqual('Not a time', self._encode(empty)['timestamp_desc'])

    def _encode(self, row):
        return json.loads(json.dumps(row, cls=HindsightEncoder))

    def test_jsonl(self):
        self.chrome.get_browsing_topics(self.tmp, 'BrowsingTopicsSiteData')
        self.chrome.get_browsing_topics_epochs(self.tmp, 'BrowsingTopicsState')
        usage = self._encode(self._rows('site setting (browsing topics)')[0])
        self.assertEqual(('chrome:browsing_topics:usage', 'Chrome Browsing Topics', 'Last Used Time'),
                         (usage['data_type'], usage['source_long'], usage['timestamp_desc']))
        topics = [self._encode(r) for r in self._rows('site setting (browsing topics epoch)')]
        self.assertEqual({('chrome:browsing_topics:topic', 'Calculation Time')},
                         {(t['data_type'], t['timestamp_desc']) for t in topics})
        self.assertIn('Topic 243: News: Calculated from browsing; observed by: none recorded; taxonomy v2, model v5',
                      [t['message'] for t in topics])
        self.assertTrue(any(self._encode(r)['message'].startswith(
            'Topics API call on www.shop.example: Called by social.example;')
            for r in self._rows('site setting (browsing topics)')))

    def test_other_site_settings_keep_their_type(self):
        item = self._encode(Chrome.SiteSetting(self.tmp, 'a.example', None, 'images', 'blocked', ''))
        self.assertEqual(('chrome:site_setting:entry', 'Updated site setting: images: blocked'),
                         (item['data_type'], item['message']))

    def test_an_infinite_usage_time(self):
        con = sqlite3.connect(os.path.join(self.tmp, 'BrowsingTopicsSiteData'))
        con.execute('UPDATE browsing_topics_api_usages SET last_usage_time = 1e999')
        con.commit()
        con.close()
        self.assertEqual(3, self.chrome.get_browsing_topics(self.tmp, 'BrowsingTopicsSiteData'))
        self.assertEqual({None}, {r.timestamp for r in self._rows('site setting (browsing topics)')})

    def test_a_limited_run_says_why_a_host_has_no_name(self):
        # "--only all" is a filter too, but leaves nothing out.
        self.chrome.artifact_filter = ArtifactFilter.from_selectors(['all'])
        self.assertTrue(self.chrome.artifact_filter.is_active)
        self.chrome.get_browsing_topics(self.tmp, 'BrowsingTopicsSiteData')
        self.assertEqual({''}, {r.interpretation for r in self._rows('site setting (browsing topics)')})
        self.chrome.parsed_artifacts = [
            r for r in self.chrome.parsed_artifacts if not r.row_type.startswith('site setting')]
        self.chrome.artifact_filter = ArtifactFilter(only=['browsing-topics'])
        self.chrome.artifact_filter.note_skipped('history')
        self.chrome.get_browsing_topics(self.tmp, 'BrowsingTopicsSiteData')
        for row in self._rows('site setting (browsing topics)'):
            self.assertEqual(row.url.startswith('Hashed'), 'may identify more' in row.interpretation)

    def test_unreadable_state_is_a_failed_artifact(self):
        with open(os.path.join(self.tmp, 'BrowsingTopicsState'), 'w', encoding='utf-8') as f:
            f.write('{not json')
        self.assertIsNone(self.chrome.get_browsing_topics_epochs(self.tmp, 'BrowsingTopicsState'))


if __name__ == '__main__':
    unittest.main()
