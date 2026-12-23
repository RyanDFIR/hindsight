import datetime
import os
import sqlite3
import struct
import tempfile
import unittest

from pyhindsight.browsers.firefox import Firefox

UTC = datetime.timezone.utc


def slot(key, value, score=1, day=19814):
    """A record laid out as write_entry in Firefox's data_storage/src/lib.rs does it, with the
    offsets written out here so that they don't come from the parser."""
    body = struct.pack('>HH', score, day) + key.encode().ljust(256, b'\0') + value.encode().ljust(24, b'\0')
    checksum = 0
    for (word,) in struct.iter_unpack('>H', body):
        checksum ^= word
    record = struct.pack('>H', checksum) + body
    assert len(record) == 286
    return record


class FirefoxProfile(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = tmp.name
        self.firefox = Firefox(self.path, timezone=UTC, no_copy=True, temp_dir=None)


class TestHsts(FirefoxProfile):
    def rows(self, *slots):
        with open(os.path.join(self.path, 'SiteSecurityServiceState.bin'), 'wb') as f:
            f.write(b''.join(slots))
        self.result = self.firefox.get_hsts(self.path)
        return self.firefox.parsed_artifacts

    def test_a_record(self):
        row, = self.rows(slot('a.example', '1743501578879,1,1'))
        self.assertEqual(('a.example', 'Enforced'), (row.url, row.value))
        self.assertIn('expires 2025-04-01T09:59:38.879+00:00; includeSubdomains=true; state=1', row.interpretation)
        self.assertIn('last accessed on 2024-04-01 (UTC day)', row.interpretation)

    def test_the_day_does_not_decide_whether_a_record_is_kept(self):
        # Day 0x50xx was once taken for a "P" at the start of the key, and no other was kept.
        days = (1, 17000, 0x5001, 0x5100, 40000)
        rows = self.rows(*(slot(f'{day}.example', '1743501578879,1,0', day=day) for day in days))
        self.assertEqual([f'{day}.example' for day in days], [row.url for row in rows])

    def test_a_knockout_is_not_enforced(self):
        row, = self.rows(slot('a.example', '0,2,0'))
        self.assertEqual('Not enforced', row.value)
        self.assertIn("state=2 (overrides Firefox's built-in HSTS list)", row.interpretation)
        # An expiry of 0 is never, not 1970.
        self.assertIn('never expires; ', row.interpretation)
        self.assertNotIn('1970', row.interpretation)

    def test_values_firefox_would_not_accept(self):
        # The last two are the same host and value, but still two records.
        bad = ('1743501578879,3,1', '1743501578879,1,1junk', '1743501578879,1', '1743501578879,1,2', 'x', 'x')
        rows = self.rows(*(slot(f'b.example^userContextId={n}', value) for n, value in enumerate(bad)),
                         slot('a.example', '1743501578879,1,1,2'))
        self.assertEqual(['a.example'], [row.url for row in rows])
        self.assertEqual((1, len(bad)), (self.result.count, self.result.unparsed_records))

    def test_an_expiry_in_9999_shows_the_date(self):
        # fromtimestamp raises OSError for this on Windows.
        row, = self.rows(slot('a.example', '253402214400000,1,1'))
        self.assertIn('expires 9999-12-31T00:00:00', row.interpretation)

    def test_a_partitioned_host(self):
        row, = self.rows(slot('z.a.example^partitionKey=%28https%2Ca.example%29', '1743501578879,1,1'))
        self.assertEqual('z.a.example', row.url)
        self.assertIn('originAttributes=^partitionKey=(https,a.example)', row.interpretation)

    def test_a_key_from_the_older_file(self):
        rows = self.rows(slot('a.example:HSTS', '1743501578879,1,1'),
                         slot('b.example^userContextId=1:HSTS', '1743501578879,1,1'))
        self.assertEqual(['a.example', 'b.example'], [row.url for row in rows])
        self.assertIn('originAttributes=^userContextId=1', rows[1].interpretation)
        self.assertNotIn('HSTS', rows[1].interpretation)

    def test_unused_unset_and_damaged_records(self):
        damaged = bytearray(slot('b.example', '1743501578879,1,1'))
        damaged[10] ^= 1
        with self.assertLogs('pyhindsight', 'WARNING') as logs:
            rows = self.rows(b'\0' * 286, slot('unset.example', '0,0,0'), bytes(damaged),
                             slot('a.example', '1743501578879,1,1'), b'cut short')
        self.assertEqual(['a.example'], [row.url for row in rows])
        # The damaged record and the one cut short. Unused and unset ones are not failures.
        self.assertEqual((1, 2), (self.result.count, self.result.unparsed_records))
        self.assertIn('1 damaged records', ''.join(logs.output))


class TestTrackingLabels(FirefoxProfile):
    def test_bounce_tracking_entry_types(self):
        with sqlite3.connect(os.path.join(self.path, 'bounce-tracking-protection.sqlite')) as con:
            con.execute('CREATE TABLE sites (originAttributeSuffix, siteHost, entryType, timeStamp)')
            con.executemany('INSERT INTO sites VALUES (?, ?, ?, ?)', [
                ('', 'tracker.example', 0, 1711965578000000), ('', 'visited.example', 1, 1711965578000000)])
        con.close()
        self.firefox.get_bounce_tracking(self.path)
        self.assertEqual({'tracker.example': 'Bounce tracker', 'visited.example': 'User activation'},
                         {row.url: row.value for row in self.firefox.parsed_artifacts})

    def test_content_blocking_types(self):
        # The _ID constants in nsITrackingDBService.idl.
        labels = ['Other cookie', 'Tracking content', 'Tracking cookie', 'Cryptominer', 'Fingerprinter',
                  'Social tracker', 'Suspicious fingerprinter', 'Bounce tracker']
        with sqlite3.connect(os.path.join(self.path, 'protections.sqlite')) as con:
            con.execute('CREATE TABLE events (type, count, timestamp)')
            con.executemany('INSERT INTO events VALUES (?, ?, ?)', [(n, 2, '2024-04-01') for n in range(8)])
        con.close()
        self.firefox.get_content_blocking(self.path)
        self.assertEqual([f'{label} blocked: 2' for label in labels],
                         [row.value for row in self.firefox.parsed_artifacts])


if __name__ == '__main__':
    unittest.main()
