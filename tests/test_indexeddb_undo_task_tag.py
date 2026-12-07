"""A malformed undo-task tag leaves nothing behind, it does not assert.

Inside a scopes log record the reader walks a small protobuf by hand and checked
the wire type of each field with `assert`. A corrupt or unknown byte raised
AssertionError out of the whole IndexedDB walk, and `-O` removed the check so the
field was read with a length that did not mean anything.
"""

import unittest
from types import SimpleNamespace

from pyhindsight.lib.ccl_chromium_reader.ccl_chromium_indexeddb import IndexedDb
from pyhindsight.lib.ccl_chromium_reader.storage_formats import ccl_leveldb

PREFIX = bytes.fromhex("00 00 00 00 32")
LOG_METADATA_BYTE = b"\x02"


def _log_record(value):
    user_key = PREFIX + LOG_METADATA_BYTE + b"\x01" + b"\x00" + b"\x00" * 8
    return SimpleNamespace(
        state=ccl_leveldb.KeyState.Live,
        user_key=user_key,
        key=user_key,
        value=value,
    )


def _scopes(value):
    db = object.__new__(IndexedDb)
    db._fetched_records = [_log_record(value)]
    return list(db.get_undo_task_scopes())


class TestMalformedUndoTaskTag(unittest.TestCase):
    def test_a_tag_with_the_wrong_wire_type_is_skipped(self):
        # root tag: field 1, wire type 2; then one inner tag with wire type 0
        inner = b"\x08"
        value = b"\x0a" + bytes([len(inner)]) + inner
        self.assertEqual(_scopes(value), [])

    def test_a_record_with_no_put_task_is_skipped(self):
        self.assertEqual(_scopes(b""), [])


if __name__ == "__main__":
    unittest.main()
