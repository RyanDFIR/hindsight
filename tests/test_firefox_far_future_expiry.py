"""Far-future Firefox expiry times convert the same on every OS.

`datetime.fromtimestamp` raises OSError on Windows past about year 3000, so a cookie set
to expire on 9999-12-31 (a common "never expires" value) lost its expiry on Windows and
kept it on Linux. Both parsers now add the value to the Unix epoch instead.
"""

import datetime
import os
import shutil
import sqlite3
import tempfile
import unittest

from pyhindsight.browsers.firefox import Firefox

# 9999-12-31T00:00:00Z, as written by sites that mean "never expires".
FAR_FUTURE_SECONDS = 253402214400
FAR_FUTURE = datetime.datetime(9999, 12, 31, tzinfo=datetime.timezone.utc)


def _make_firefox(profile):
    ff = Firefox(profile, no_copy=True, temp_dir=None, timezone=datetime.timezone.utc)
    ff.parsed_artifacts = []
    ff.parsed_storage = []
    ff.preferences = []
    return ff


class FarFutureExpiryTest(unittest.TestCase):
    def setUp(self):
        self.profile = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.profile, ignore_errors=True)

    def test_a_cookie_expiring_in_9999_keeps_its_expiry(self):
        conn = sqlite3.connect(os.path.join(self.profile, 'cookies.sqlite'))
        conn.execute(
            'CREATE TABLE moz_cookies (name TEXT, value TEXT, host TEXT, path TEXT, '
            'expiry INTEGER, lastAccessed INTEGER, creationTime INTEGER, '
            'isSecure INTEGER, isHttpOnly INTEGER, sameSite INTEGER)')
        conn.execute(
            'INSERT INTO moz_cookies VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            ('G_ENABLED_IDPS', 'google', '.disqus.com', '/', FAR_FUTURE_SECONDS,
             1705320000000000, 1705320000000000, 0, 0, 0))
        conn.commit()
        conn.close()

        ff = _make_firefox(self.profile)
        ff.get_cookies(self.profile, 'cookies.sqlite')

        created = [a for a in ff.parsed_artifacts if a.row_type == 'cookie (created)']
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].expires_utc, FAR_FUTURE)

    def test_an_hsts_entry_expiring_in_9999_shows_the_date(self):
        record = bytearray(Firefox._HSTS_RECORD_SIZE)
        key = b'P:example.com'
        record[Firefox._HSTS_KEY_OFFSET:Firefox._HSTS_KEY_OFFSET + len(key)] = key
        value = f'{FAR_FUTURE_SECONDS * 1000},1,1'.encode()
        record[Firefox._HSTS_VALUE_OFFSET:Firefox._HSTS_VALUE_OFFSET + len(value)] = value
        with open(os.path.join(self.profile, 'SiteSecurityServiceState.bin'), 'wb') as f:
            f.write(bytes(record))

        ff = _make_firefox(self.profile)
        self.assertEqual(ff.get_hsts(self.profile), 1)

        interpretation = ff.parsed_artifacts[0].interpretation
        self.assertIn('expires 9999-12-31T00:00:00', interpretation)
        self.assertNotIn(str(FAR_FUTURE_SECONDS * 1000), interpretation)


if __name__ == '__main__':
    unittest.main()
