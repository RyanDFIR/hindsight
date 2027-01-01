import pytest
import json
import os
import struct
import tempfile
import unittest

from pyhindsight import utils
from pyhindsight.browsers.firefox import Firefox


def _make_cache2_entry(url_key, body=b'ok'):
    # Minimal valid cache2 entry (v2 header + key + trailer offset)
    meta_offset = len(body)
    key_bytes = url_key.encode('ascii')
    n_chunks = (meta_offset + 256 * 1024 - 1) // (256 * 1024) if meta_offset else 0
    chunk_hashes = b'\x00\x00' * n_chunks
    meta_header = struct.pack(
        '>IIIIIIII',
        0,           # crc
        2,           # version
        1,           # fetch_count
        1700000000,  # last_fetched
        1700000000,  # last_modified
        1,           # frecency
        0,           # expiration
        len(key_bytes),
    )
    meta_flags = struct.pack('>I', 0)
    meta = meta_header + meta_flags + key_bytes + b'\x00'
    return body + chunk_hashes + meta + struct.pack('>I', meta_offset)


class FirefoxTempCopyTests(unittest.TestCase):
    def _populate_profile(self, profile_dir):
        with open(os.path.join(profile_dir, 'prefs.js'), 'w', encoding='utf-8') as f:
            f.write('user_pref("browser.startup.homepage", "https://example.org/");\n')
        with open(os.path.join(profile_dir, 'logins.json'), 'w', encoding='utf-8') as f:
            json.dump({'logins': [{
                'hostname': 'https://login.example.org',
                'timeCreated': 1700000000000,
                'timeLastUsed': 1700001000000,
                'timePasswordChanged': 1700002000000,
            }]}, f)
        with open(os.path.join(profile_dir, 'extensions.json'), 'w', encoding='utf-8') as f:
            json.dump({'addons': [{'id': 'ext@example.org', 'version': '1.0', 'type': 'extension'}]}, f)
        with open(os.path.join(profile_dir, 'SiteSecurityServiceState.bin'), 'wb') as f:
            f.write(b'')
        backups = os.path.join(profile_dir, 'bookmarkbackups')
        os.makedirs(backups, exist_ok=True)
        with open(os.path.join(backups, 'bookmarks.json'), 'w', encoding='utf-8') as f:
            json.dump({'children': [{
                'typeCode': 1,
                'title': 'Example',
                'uri': 'https://example.org/',
                'dateAdded': 1700000000000000,
            }]}, f)
        cache_dir = os.path.join(profile_dir, 'cache2', 'entries')
        os.makedirs(cache_dir, exist_ok=True)
        with open(os.path.join(cache_dir, 'ENTRY1'), 'wb') as f:
            f.write(_make_cache2_entry('https://cache.example.org/'))
        return cache_dir

    def test_stage_file_copies_when_no_copy_false(self):
        with tempfile.TemporaryDirectory() as profile_dir, tempfile.TemporaryDirectory() as tmp_dir:
            cache_dir = self._populate_profile(profile_dir)
            ff = Firefox(profile_dir, temp_dir=tmp_dir, no_copy=False)
            self.assertGreater(ff.get_preferences(profile_dir), 0)
            self.assertEqual(ff.get_logins(profile_dir), 3)
            self.assertEqual(ff.get_extensions(profile_dir), 1)
            self.assertEqual(ff.get_hsts(profile_dir), 0)
            self.assertEqual(ff.get_bookmark_backups(profile_dir).count, 1)
            res = ff.get_cache(cache_dir)
            self.assertEqual(res.count, 1)
            self.assertFalse(res.is_partial)

            copied = os.listdir(ff.copy_dir())
            basenames = {name.split('_', 1)[1] for name in copied if '_' in name}
            self.assertTrue({
                'prefs.js',
                'logins.json',
                'extensions.json',
                'SiteSecurityServiceState.bin',
            }.issubset(basenames), copied)
            # Staged cache2 entries and bookmark backups are removed immediately after parsing to bound disk usage.
            self.assertNotIn('ENTRY1', basenames)
            self.assertNotIn('bookmarks.json', basenames)

    def test_stage_file_reads_in_place_when_no_copy_true(self):
        with tempfile.TemporaryDirectory() as profile_dir, tempfile.TemporaryDirectory() as tmp_dir:
            cache_dir = self._populate_profile(profile_dir)
            ff = Firefox(profile_dir, temp_dir=tmp_dir, no_copy=True)
            self.assertGreater(ff.get_preferences(profile_dir), 0)
            self.assertEqual(ff.get_logins(profile_dir), 3)
            self.assertEqual(ff.get_extensions(profile_dir), 1)
            self.assertEqual(ff.get_hsts(profile_dir), 0)
            self.assertEqual(ff.get_bookmark_backups(profile_dir).count, 1)
            res = ff.get_cache(cache_dir)
            self.assertEqual(res.count, 1)
            self.assertFalse(res.is_partial)

            staged = utils.stage_file(ff, os.path.join(profile_dir, 'prefs.js'))
            self.assertEqual(staged, os.path.join(profile_dir, 'prefs.js'))
            self.assertEqual(os.listdir(tmp_dir), [])

    def test_stage_file_avoids_same_basename_collisions(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2, tempfile.TemporaryDirectory() as tmp_dir:
            p1 = os.path.join(d1, 'same.json')
            p2 = os.path.join(d2, 'same.json')
            with open(p1, 'w', encoding='utf-8') as f:
                f.write('{"v":1}')
            with open(p2, 'w', encoding='utf-8') as f:
                f.write('{"v":2}')
            ff = Firefox(d1, temp_dir=tmp_dir, no_copy=False)
            s1 = utils.stage_file(ff, p1)
            s2 = utils.stage_file(ff, p2)
            self.assertNotEqual(s1, s2)
            with open(s1, 'r', encoding='utf-8') as f:
                self.assertEqual(f.read(), '{"v":1}')
            with open(s2, 'r', encoding='utf-8') as f:
                self.assertEqual(f.read(), '{"v":2}')

    def test_stage_file_bounds_long_filename(self):
        with tempfile.TemporaryDirectory() as profile_dir, tempfile.TemporaryDirectory() as tmp_dir:
            long_name = ('a' * 245) + '.json'
            src = os.path.join(profile_dir, long_name)
            try:
                with open(src, 'w', encoding='utf-8') as f:
                    f.write('{"ok":true}')
            except OSError as e:
                self.skipTest(f'filesystem rejected 250-byte fixture path: {e}')
            ff = Firefox(profile_dir, temp_dir=tmp_dir, no_copy=False)
            staged = utils.stage_file(ff, src)
            self.assertLessEqual(len(os.path.basename(staged).encode('utf-8')), 120)
            self.assertTrue(staged.endswith('.json'))
            with open(staged, 'r', encoding='utf-8') as f:
                self.assertEqual(f.read(), '{"ok":true}')

    def test_decompress_jsonlz4_reports_display_path(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            staged = os.path.join(tmp_dir, 'staged_copy.jsonlz4')
            with open(staged, 'wb') as f:
                f.write(b'notlz400')
            with self.assertLogs('pyhindsight.browsers.firefox', level='WARNING') as cm:
                self.assertIsNone(Firefox._decompress_jsonlz4(staged, display_path='/evidence/orig.jsonlz4'))
            self.assertTrue(any('/evidence/orig.jsonlz4' in line for line in cm.output), cm.output)


if __name__ == '__main__':
    unittest.main()


def test_stage_file_removes_partial_on_error(tmp_path, monkeypatch):
    from unittest.mock import MagicMock
    from pyhindsight import utils

    src = tmp_path / "entry.bin"
    src.write_bytes(b"hello")
    copy_dir = tmp_path / "staged"
    copy_dir.mkdir()
    browser = MagicMock()
    browser.no_copy = False
    browser.copy_dir.return_value = str(copy_dir)

    def failing_copy(_src, dst):
        with open(dst, "wb") as fh:
            fh.write(b"partial")
        raise OSError("disk full")

    monkeypatch.setattr(utils.shutil, "copyfile", failing_copy)
    with pytest.raises(OSError, match="disk full"):
        utils.stage_file(browser, str(src))
    assert list(copy_dir.iterdir()) == []

def test_get_cache_records_copy_and_parse_failures(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    entries = profile / "cache2" / "entries"
    entries.mkdir(parents=True)
    bad_copy = entries / "copy_fail"
    bad_copy.write_bytes(b"x")
    bad_parse = entries / "corrupt"
    bad_parse.write_bytes(b"not a valid cache2 entry")
    good = entries / "good"
    good.write_bytes(_make_cache2_entry("https://example.com/ok"))

    ff = Firefox(str(profile), temp_dir=str(tmp_path / "tmp"), no_copy=False)
    orig_stage = ff._stage_file

    def maybe_fail(path):
        if os.path.basename(path) == "copy_fail":
            raise OSError("permission denied")
        return orig_stage(path)

    monkeypatch.setattr(ff, "_stage_file", maybe_fail)
    res = ff.get_cache(str(entries))
    assert res.count == 1
    assert res.unparsed_sources == 1
    assert res.unparsed_records == 1
    assert res.is_partial is True


def test_corrupt_jsonlz4_recorded_as_unparsed(tmp_path):
    profile = tmp_path / "profile"
    backups = profile / "bookmarkbackups"
    backups.mkdir(parents=True)
    bad_bm = backups / "bookmarks-corrupt.jsonlz4"
    bad_bm.write_bytes(b"notlz400")
    sessions = profile / "sessionstore-backups"
    sessions.mkdir(parents=True)
    bad_ss = sessions / "recovery.jsonlz4"
    bad_ss.write_bytes(b"notlz400")

    ff = Firefox(str(profile), temp_dir=str(tmp_path / "tmp"), no_copy=False)
    bm_res = ff.get_bookmark_backups(str(profile))
    ss_res = ff.get_sessionstore(str(profile))
    assert bm_res.count == 0
    assert ss_res.count == 0
    assert bm_res.unparsed_sources == 1
    assert ss_res.unparsed_sources == 1
    assert bm_res.is_partial and ss_res.is_partial
