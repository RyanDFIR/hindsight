import collections
import datetime
import os
import shutil
import sqlite3
import tempfile
import unittest
from pyhindsight.browsers.chrome import Chrome, log_unknown_download_codes


class TestGetDownloads(unittest.TestCase):

    def test_get_downloads(self):

        test_config = [
            {'version':  [1], 'record_count': 2, 'wikipedia_record': 0, 'wikipedia_timestamp': datetime.datetime(2013, 6, 5, 4, 28, 30, tzinfo=datetime.timezone.utc)},
            {'version': [10], 'record_count': 2, 'wikipedia_record': 0, 'wikipedia_timestamp': datetime.datetime(2013, 6, 27, 4, 23, 25, tzinfo=datetime.timezone.utc)},
            {'version': [20], 'record_count': 2, 'wikipedia_record': 0, 'wikipedia_timestamp': datetime.datetime(2013, 6, 30, 21, 26, 5, tzinfo=datetime.timezone.utc)},
            {'version': [30], 'record_count': 2, 'wikipedia_record': 0, 'wikipedia_timestamp': datetime.datetime(2013, 10, 2, 23, 17, 29, 397160, tzinfo=datetime.timezone.utc)},
            {'version': [60], 'record_count': 2, 'wikipedia_record': 0, 'wikipedia_timestamp': datetime.datetime(2017, 8, 5, 22, 6, 52, 88355, tzinfo=datetime.timezone.utc)}
        ]

        for config in test_config:
            with self.subTest(config):
                test_instance = Chrome(os.path.join('tests', 'fixtures', 'profiles', '{:02d}'.format(config['version'][0])), version=config['version'], no_copy=True)

                test_instance.get_downloads(test_instance.profile_path, 'History', test_instance.version, 'download')

                # Total number of records parsed; make sure we aren't dropping/adding any
                self.assertEqual(len(test_instance.parsed_artifacts), config['record_count'])

                # Wikipedia Computer Forensics file download record; make sure it parses as expected
                self.assertIn(test_instance.parsed_artifacts[config['wikipedia_record']].url,
                              ['http://upload.wikimedia.org/wikipedia/commons/7/7a/Hard_disk.jpg',
                               'https://upload.wikimedia.org/wikipedia/commons/7/7a/Hard_disk.jpg'])

                self.assertEqual(test_instance.parsed_artifacts[config['wikipedia_record']].timestamp, config['wikipedia_timestamp'])

                self.assertEqual(test_instance.parsed_artifacts[config['wikipedia_record']].received_bytes, 1387537)

                self.assertIn(test_instance.parsed_artifacts[config['wikipedia_record']].value,
                              ['C:\\Users\\Ryan\\Downloads\\Hard_disk.jpg',
                               'C:\\Users\\Ryan\\Documents\\Downloads\\Hard_disk.jpg',
                               'C:\\Users\\IEUser\\Downloads\\Hard_disk.jpg'])


class TestDownloadCodes(unittest.TestCase):
    """Codes Chromium added for a download that policy sends to cloud storage.

    From components/download/public/common/download_danger_type.h and
    download_interrupt_reason_values.h.
    """

    def decode(self, danger_type, interrupt_reason):
        item = Chrome.DownloadItem(
            'Default', 1, 'https://files.example.com/report.xlsx', 10, 100, 4,
            danger_type=danger_type, interrupt_reason=interrupt_reason)
        item.decode_danger_type()
        item.decode_interrupt_reason()
        return item.danger_type_friendly, item.interrupt_reason_friendly

    def test_forced_save_to_cloud(self):
        self.assertEqual(self.decode(24, 51), ('Forced Save to Google Drive', 'Local Download Blocked'))
        self.assertEqual(self.decode(25, 51), ('Forced Save to OneDrive', 'Local Download Blocked'))

    def test_unknown_codes_keep_their_number(self):
        # XLSX and SQLite write only the label, so an unknown code has to carry its number.
        self.assertEqual(self.decode(999, 998), ('[Error - Unknown Danger Code: 999]',
                                                 '[Error - Unknown Interrupt Code: 998]'))
        item = Chrome.DownloadItem('Default', 1, 'https://files.example.com/report.xlsx', 10, 100, 997)
        item.decode_download_state()
        self.assertEqual(item.state_friendly, '[Error - Unknown State: 997]')


class TestUnknownCodeLogging(unittest.TestCase):
    """Unknown codes are logged once per distinct value with a count, not once per download."""

    LOGGER = 'pyhindsight.browsers.chrome'

    def item(self, danger_type=None, interrupt_reason=None, state=1):
        return Chrome.DownloadItem(
            'Default', 1, 'https://files.example.com/report.xlsx', 10, 100, state,
            danger_type=danger_type, interrupt_reason=interrupt_reason)

    def test_collector_counts_instead_of_logging(self):
        unknown_codes = collections.Counter()
        items = [self.item(999, 998, 997) for _ in range(3)] + [self.item(1, 0, 1)]
        with self.assertNoLogs(self.LOGGER):
            for item in items:
                item.decode_interrupt_reason(unknown_codes)
                item.decode_danger_type(unknown_codes)
                item.decode_download_state(unknown_codes)
        self.assertEqual(unknown_codes, {('interrupt code', 998): 3, ('danger code', 999): 3,
                                         ('download state', 997): 3})
        # The labels in the output are unchanged.
        self.assertEqual(items[0].danger_type_friendly, '[Error - Unknown Danger Code: 999]')
        self.assertEqual(items[0].interrupt_reason_friendly, '[Error - Unknown Interrupt Code: 998]')
        self.assertEqual(items[0].state_friendly, '[Error - Unknown State: 997]')

    def test_without_collector_logs_each_download(self):
        # Callers that don't pass a collector keep the old per-download line.
        item = self.item(danger_type=999)
        with self.assertLogs(self.LOGGER, 'ERROR') as logs:
            item.decode_danger_type()
        self.assertEqual(logs.output, [f'ERROR:{self.LOGGER}: - Error decoding danger code 999 '
                                       f'for download "https://files.example.com/report.xlsx"'])

    def test_summary_one_line_per_code(self):
        unknown_codes = collections.Counter({('danger code', 999): 3, ('danger code', 50): 1,
                                             ('interrupt code', 998): 2})
        with self.assertLogs(self.LOGGER, 'ERROR') as logs:
            log_unknown_download_codes(unknown_codes)
        self.assertEqual(logs.output, [
            f'ERROR:{self.LOGGER}: - Error decoding danger code 999 for 3 downloads',
            f'ERROR:{self.LOGGER}: - Error decoding danger code 50 for 1 download',
            f'ERROR:{self.LOGGER}: - Error decoding interrupt code 998 for 2 downloads'])

    def test_summary_empty(self):
        with self.assertNoLogs(self.LOGGER):
            log_unknown_download_codes(collections.Counter())

    def test_get_downloads_logs_once(self):
        # Both downloads in the v60 fixture get the same unknown danger type and interrupt
        # reason; each code is logged once with the count.
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory)
        shutil.copy(os.path.join('tests', 'fixtures', 'profiles', '60', 'History'), directory)
        conn = sqlite3.connect(os.path.join(directory, 'History'))
        conn.execute('UPDATE downloads SET danger_type = 999, interrupt_reason = 998')
        conn.commit()
        conn.close()

        browser = Chrome(directory, version=[60], no_copy=True)
        with self.assertLogs(self.LOGGER, 'ERROR') as logs:
            browser.get_downloads(browser.profile_path, 'History', browser.version, 'download')
        decode_lines = [line for line in logs.output if 'Error decoding' in line]
        self.assertEqual(decode_lines, [
            f'ERROR:{self.LOGGER}: - Error decoding interrupt code 998 for 2 downloads',
            f'ERROR:{self.LOGGER}: - Error decoding danger code 999 for 2 downloads'])
        self.assertEqual(len(browser.parsed_artifacts), 2)
        for item in browser.parsed_artifacts:
            self.assertEqual(item.danger_type_friendly, '[Error - Unknown Danger Code: 999]')
            self.assertEqual(item.interrupt_reason_friendly, '[Error - Unknown Interrupt Code: 998]')


if __name__ == '__main__':
    unittest.main()
