"""An unknown TransportSecurity version reads no HSTS entries, it does not assert.

The file is written by the browser, so its `version` is profile data. Validating
it with `assert` meant a future version crashed the HSTS artifact, and running
with `-O` removed the check, half-reading a format this code does not know.
"""

import json
import pathlib
import tempfile
import unittest

from pyhindsight.browsers.chrome import Chrome


def _chrome(profile_path):
    chrome = object.__new__(Chrome)
    chrome.profile_path = profile_path
    chrome.timezone = None
    chrome.parsed_artifacts = []
    chrome.hsts_hashes = {}
    chrome.build_hsts_domain_hashes = lambda: None
    return chrome


def _write(directory, payload):
    path = pathlib.Path(directory) / "TransportSecurity"
    path.write_text(json.dumps(payload), encoding="utf-8")


class TestUnsupportedTransportSecurityVersion(unittest.TestCase):
    def test_an_unknown_version_reads_no_entries_and_says_so(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp, {"version": 3, "sts": [{"host": "abc", "sts_observed": 1}]})
            chrome = _chrome(tmp)
            result = chrome.get_transport_security(tmp, "TransportSecurity")
        # None, not 0: "could not read this file" is not "read it, it held nothing".
        self.assertIsNone(result)
        self.assertEqual(chrome.parsed_artifacts, [])
        # The reason reaches the artifact's summary line, not only the log.
        self.assertTrue(chrome.last_open_failure[0].endswith("TransportSecurity"))
        self.assertEqual(chrome.last_open_failure[1], "unsupported version 3")

    def test_version_two_still_reads_its_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp, {
                "version": 2,
                "sts": [{"host": "abc123", "sts_observed": 1699999999}],
            })
            chrome = _chrome(tmp)
            count = chrome.get_transport_security(tmp, "TransportSecurity")
        self.assertEqual(count, 1)
        self.assertEqual(len(chrome.parsed_artifacts), 1)
        record = chrome.parsed_artifacts[0]
        self.assertEqual(record.url, "Encoded domain: abc123")
        self.assertIn("hsts", record.row_type)


if __name__ == "__main__":
    unittest.main()
