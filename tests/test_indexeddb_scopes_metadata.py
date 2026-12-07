"""An unknown scopes metadata byte skips its record, it does not stop the parse.

IndexedDB scopes records start with a fixed prefix and one byte naming what the
record holds (global metadata, scope metadata, log). The reader validated that
byte with `assert`, and asserts are for programmer errors, not for bytes that a
newer Chromium is free to invent: an unknown value raised AssertionError out of
the whole IndexedDB walk, and running with `-O` removed the check entirely.
"""

import unittest
from types import SimpleNamespace

from pyhindsight.lib.ccl_chromium_reader.ccl_chromium_indexeddb import IndexedDb
from pyhindsight.lib.ccl_chromium_reader.storage_formats import ccl_leveldb

PREFIX = bytes.fromhex("00 00 00 00 32")


def _db(records):
    """An IndexedDb with only the fetched records the scopes reader walks."""
    db = object.__new__(IndexedDb)
    db._fetched_records = records
    return db


def _record(user_key, value=b""):
    return SimpleNamespace(
        state=ccl_leveldb.KeyState.Live,
        user_key=user_key,
        key=user_key,
        value=value,
    )


def _scopes(records):
    return list(_db(records).get_undo_task_scopes())


class TestUnknownScopesMetadataByte(unittest.TestCase):
    def test_an_unknown_metadata_byte_is_skipped(self):
        self.assertEqual(_scopes([_record(PREFIX + b"\x09")]), [])

    def test_a_known_global_metadata_record_is_skipped_too(self):
        self.assertEqual(_scopes([_record(PREFIX + b"\x00")]), [])

    def test_a_record_without_the_prefix_is_ignored(self):
        self.assertEqual(_scopes([_record(b"some other key")]), [])

    def test_a_non_live_record_is_ignored(self):
        record = _record(PREFIX + b"\x09")
        record.state = ccl_leveldb.KeyState.Deleted
        self.assertEqual(_scopes([record]), [])


if __name__ == "__main__":
    unittest.main()
