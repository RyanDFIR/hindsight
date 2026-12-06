import logging
import os
import sqlite3
import tempfile
import unittest

from pyhindsight.browsers.firefox import Firefox


def _utf16_code_unit_len(text):
    return len(text.encode('utf-16-le', errors='surrogatepass')) // 2


class TestFirefoxLocalStorageEncoding(unittest.TestCase):
    """Gecko LSValue stores conversion_type=1 as UTF-8 (UTF16_UTF8) and =0 as UTF-16-LE (NONE)."""

    def _run_local_storage(self, rows):
        profile = tempfile.mkdtemp()
        ls_dir = os.path.join(profile, 'storage', 'default', 'https+++example.com', 'ls')
        os.makedirs(ls_dir, exist_ok=True)
        db_path = os.path.join(ls_dir, 'data.sqlite')
        conn = sqlite3.connect(db_path)
        try:
            conn.executescript(
                """
                CREATE TABLE database (origin TEXT NOT NULL);
                CREATE TABLE data (
                    key TEXT PRIMARY KEY,
                    utf16_length INTEGER NOT NULL,
                    conversion_type INTEGER NOT NULL,
                    compression_type INTEGER NOT NULL,
                    last_access_time INTEGER NOT NULL,
                    value BLOB NOT NULL
                );
                """
            )
            conn.execute("INSERT INTO database VALUES ('https://example.com')")
            conn.executemany(
                "INSERT INTO data VALUES (?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()
        finally:
            conn.close()

        browser = Firefox(profile, no_copy=True, temp_dir=None)
        result = browser.get_local_storage(profile)
        return browser.parsed_storage, result

    def test_conversion_type_1_decodes_non_ascii_utf8_matching_utf16_length(self):
        expected = 'café — 日本語 🚀'
        utf16_len = _utf16_code_unit_len(expected)
        items, result = self._run_local_storage([
            ('greeting', utf16_len, 1, 0, 0, expected.encode('utf-8')),
        ])

        self.assertEqual(1, len(items))
        self.assertEqual(expected, items[0].value)
        self.assertEqual(utf16_len, _utf16_code_unit_len(items[0].value))
        self.assertFalse(result.is_partial)
        self.assertEqual(0, result.unparsed_records)

    def test_conversion_type_0_decodes_utf16_le_matching_utf16_length(self):
        expected = 'naïve 🧪'
        utf16_len = _utf16_code_unit_len(expected)
        items, result = self._run_local_storage([
            ('wide', utf16_len, 0, 0, 0, expected.encode('utf-16-le')),
        ])

        self.assertEqual(1, len(items))
        self.assertEqual(expected, items[0].value)
        self.assertEqual(utf16_len, _utf16_code_unit_len(items[0].value))
        self.assertFalse(result.is_partial)

    def test_replacement_characters_are_recorded_and_logged_not_silent(self):
        with self.assertLogs('pyhindsight', logging.DEBUG) as logs:
            items, result = self._run_local_storage([
                ('bad_utf8', 4, 1, 0, 0, b'ab\xffd'),
                ('odd_utf16', 2, 0, 0, 0, b'a\x00\xff'),
            ])

        by_key = {item.key: item for item in items}
        self.assertEqual('ab\ufffdd', by_key['bad_utf8'].value)
        self.assertEqual('a\ufffd', by_key['odd_utf16'].value)
        self.assertTrue(result.is_partial)
        self.assertEqual(2, result.unparsed_records)
        self.assertTrue(any('decode error' in msg for msg in logs.output))
        self.assertTrue(
            any('decoded with replacement characters' in msg for msg in logs.output)
        )

    def test_snappy_decompression_failure_is_not_reported_as_replacement_decoding(self):
        with self.assertLogs('pyhindsight', logging.DEBUG) as logs:
            items, result = self._run_local_storage([
                ('bad_snappy', 5, 1, 1, 0, b'\xff\xff\xff\xff\xff'),
            ])

        self.assertEqual(1, len(items))
        self.assertEqual('<snappy decompression failed: 5 bytes>', items[0].value)
        self.assertTrue(result.is_partial)
        self.assertEqual(1, result.unparsed_records)
        self.assertTrue(
            any('snappy decompression failed' in msg for msg in logs.output)
        )
        self.assertFalse(
            any('decoded with replacement characters' in msg for msg in logs.output)
        )

    def test_conversion_type_with_newline_is_escaped_in_warning_log(self):
        with self.assertLogs('pyhindsight', logging.DEBUG) as logs:
            items, result = self._run_local_storage([
                ('injected_conv', 4, '1\nFAKE WARNING line', 0, 0, b'ab\xffd'),
            ])

        self.assertEqual('ab\ufffdd', items[0].value)
        self.assertTrue(result.is_partial)
        warn_msgs = [msg for msg in logs.output if 'decode error' in msg]
        self.assertEqual(1, len(warn_msgs))
        self.assertNotIn('\nFAKE WARNING line', warn_msgs[0])
        self.assertIn("'1\\nFAKE WARNING line'", warn_msgs[0])


if __name__ == '__main__':
    unittest.main()
