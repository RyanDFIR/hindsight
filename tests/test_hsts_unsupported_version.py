"""An unknown TransportSecurity version reads no HSTS entries, it does not assert.

The file is written by the browser, so its `version` is profile data. Validating
it with `assert` meant a future version crashed the HSTS artifact - and that
running with `-O` removed the check, half-reading a format this code does not
know.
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
    chrome.build_hsts_domain_hashes = lambda: None
    return chrome


def _write(directory, payload):
    path = pathlib.Path(directory) / "TransportSecurity"
    path.write_text(json.dumps(payload), encoding="utf-8")


class TestUnsupportedTransportSecurityVersion(unittest.TestCase):
    def test_an_unknown_version_reads_no_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp, {"version": 3, "sts": [{"host": "abc", "sts_observed": 1}]})
            chrome = _chrome(tmp)
            count = chrome.get_transport_security(tmp, "TransportSecurity")
        self.assertEqual(count, 0)
        self.assertEqual(chrome.parsed_artifacts, [])

    def test_version_two_still_reads_its_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp, {"version": 2, "sts": []})
            count = _chrome(tmp).get_transport_security(tmp, "TransportSecurity")
        self.assertEqual(count, 0)


if __name__ == "__main__":
    unittest.main()
