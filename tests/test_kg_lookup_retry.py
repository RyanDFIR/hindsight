import http.client
import io
import json
import socket
import unittest
import urllib.error
import urllib.parse
from unittest import mock

from pyhindsight.browsers.chrome import Chrome

KEY = 'SECRETKEY123'


def browser(count):
    chrome = Chrome.__new__(Chrome)  # only kg_entities matters to the lookup
    chrome.kg_entities = {f'/m/{n:04d}': None for n in range(count)}
    chrome.kg_ids_sent = chrome.kg_ids_resolved = 0
    return chrome


def batch_of(request):
    return urllib.parse.parse_qs(urllib.parse.urlsplit(request.full_url).query)['ids']


def answer(request):
    """What the KG API sends back: a name for every ID asked about."""
    body = {'itemListElement': [{'result': {'@id': f'kg:{kg_id}', 'name': f'name {kg_id}'}}
                                for kg_id in batch_of(request)]}
    return io.BytesIO(json.dumps(body).encode('utf-8'))


def http_error(code):
    return urllib.error.HTTPError('https://kgsearch.googleapis.com/', code, 'nope', {}, None)


class FakeApi:
    """Calls urlopen would make, failing the ones listed in `failures` (by call number)."""

    def __init__(self, failures=None):
        self.failures = failures or {}
        self.requests = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        failure = self.failures.get(len(self.requests))
        if isinstance(failure, bytes):
            return io.BytesIO(failure)
        if failure is not None:
            raise failure
        return answer(request)


class TestKnowledgeGraphLookup(unittest.TestCase):
    """A passing network error costs one batch at most, not every batch after it.

    The lookup stopped at the first error of any kind, so one dropped connection left
    the rest of the IDs unresolved and two runs on the same evidence differed.
    """

    def setUp(self):
        patcher = mock.patch.object(Chrome, 'KG_RETRY_DELAYS', (0, 0))
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_lookup(self, chrome, api):
        with mock.patch('urllib.request.urlopen', api), \
                self.assertLogs('pyhindsight.browsers.chrome', level='INFO') as logs:
            chrome.resolve_kg_entities(KEY)
        return '\n'.join(logs.output)

    def resolved(self, chrome):
        return sum(1 for name in chrome.kg_entities.values() if name is not None)

    def test_a_reset_connection_is_retried(self):
        chrome = browser(60)  # three batches
        api = FakeApi({2: urllib.error.URLError(ConnectionResetError(10054, 'reset'))})
        self.run_lookup(chrome, api)
        self.assertEqual(60, self.resolved(chrome))
        self.assertEqual(batch_of(api.requests[1]), batch_of(api.requests[2]))

    def test_a_timeout_and_a_5xx_are_retried(self):
        chrome = browser(20)
        api = FakeApi({1: socket.timeout('timed out'), 2: http_error(503)})
        self.run_lookup(chrome, api)
        self.assertEqual(20, self.resolved(chrome))
        self.assertEqual(3, len(api.requests))

    def test_a_batch_that_keeps_failing_does_not_stop_the_rest(self):
        chrome = browser(60)
        reset = urllib.error.URLError('reset')
        api = FakeApi({1: reset, 2: reset, 3: reset})  # every try of the first batch
        output = self.run_lookup(chrome, api)
        self.assertEqual(40, self.resolved(chrome))
        self.assertIn('batch 1 of 3 (20 IDs) left unresolved', output)
        self.assertIn('1 of 3 KG API batch(es) failed', output)

    def test_a_refused_key_stops_without_retrying(self):
        chrome = browser(60)
        api = FakeApi({1: http_error(403)})
        output = self.run_lookup(chrome, api)
        self.assertEqual(1, len(api.requests))
        self.assertEqual(0, self.resolved(chrome))
        self.assertIn('Not sending the remaining 2 KG API batch(es)', output)
        self.assertIn('3 of 3 KG API batch(es) failed', output)

    def test_no_network_stops_after_two_failed_batches(self):
        chrome = browser(100)  # five batches
        api = FakeApi({n: urllib.error.URLError('no route') for n in range(1, 50)})
        output = self.run_lookup(chrome, api)
        self.assertEqual(6, len(api.requests))  # two batches, three tries each
        self.assertIn('Not sending the remaining 3 KG API batch(es)', output)

    def test_a_malformed_response_is_not_retried(self):
        chrome = browser(40)
        api = FakeApi({1: b'not json'})
        self.run_lookup(chrome, api)
        self.assertEqual(20, self.resolved(chrome))
        self.assertEqual(2, len(api.requests))

    def test_a_body_cut_short_is_retried(self):
        chrome = browser(20)
        api = FakeApi({1: http.client.IncompleteRead(b'{"item', 100)})
        self.run_lookup(chrome, api)
        self.assertEqual(20, self.resolved(chrome))
        self.assertEqual(2, len(api.requests))

    def test_valid_json_of_the_wrong_kind_skips_the_batch(self):
        # The old loop caught these; an AttributeError escaping here would end the run.
        for body in (b'null', b'[]', b'"plugh"', b'{"itemListElement": "xyzzy"}'):
            with self.subTest(body=body):
                chrome = browser(40)
                api = FakeApi({1: body})
                output = self.run_lookup(chrome, api)
                self.assertEqual(20, self.resolved(chrome))
                self.assertEqual(2, len(api.requests))  # not retried
                self.assertIn('batch 1 of 2 (20 IDs) left unresolved', output)
                # The response itself stays out of the log, quoted or decoded.
                self.assertNotIn('xyzzy', output)
                self.assertNotIn('plugh', output)

    def test_odd_elements_are_passed_over_and_the_rest_kept(self):
        chrome = browser(2)
        body = json.dumps({'itemListElement': [
            None, 'x', {'result': None}, {'result': {'@id': 5, 'name': 'n'}},
            {'result': {'@id': 'kg:/m/0000', 'name': None}},
            {'result': {'@id': 'kg:/m/0001', 'name': 'kept'}},
        ]}).encode('utf-8')
        self.run_lookup(chrome, FakeApi({1: body}))
        self.assertEqual({'/m/0000': None, '/m/0001': 'kept'}, chrome.kg_entities)

    def test_the_key_never_reaches_the_log(self):
        chrome = browser(20)
        leak = urllib.error.URLError(f'could not open https://x/?key={KEY}')
        api = FakeApi({1: leak, 2: leak, 3: leak})
        output = self.run_lookup(chrome, api)
        self.assertNotIn(KEY, output)
        self.assertIn('<redacted>', output)


if __name__ == '__main__':
    unittest.main()
