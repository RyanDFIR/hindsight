"""close() closes every store the folder opened, including history and cache.

`ChromiumProfileFolder.close()` is documented as closing "any resources currently
open in this profile folder". History and cache are opened on demand like the
others, but close() only walked local storage, session storage and IndexedDB,
leaving an open SQLite connection and an open cache behind.
"""

import unittest
from unittest.mock import Mock

from pyhindsight.lib.ccl_chromium_reader.ccl_chromium_profile_folder import (
    ChromiumProfileFolder,
)


def _folder(**stores):
    """A ChromiumProfileFolder with only the store attributes set here."""
    folder = object.__new__(ChromiumProfileFolder)
    folder._local_storage = None
    folder._session_storage = None
    folder._indexeddb_databases = None
    folder._history = None
    folder._cache = None
    for name, value in stores.items():
        setattr(folder, "_" + name, value)
    return folder


class TestCloseClosesEveryStore(unittest.TestCase):
    def test_the_history_database_is_closed(self):
        history = Mock()
        _folder(history=history).close()
        history.close.assert_called_once_with()

    def test_the_cache_is_closed(self):
        cache = Mock()
        _folder(cache=cache).close()
        cache.close.assert_called_once_with()

    def test_a_store_that_was_never_opened_is_left_alone(self):
        folder = _folder()
        folder.close()  # nothing opened, nothing to close

    def test_every_opened_store_is_closed_together(self):
        local = Mock()
        session = Mock()
        idb = Mock()
        history = Mock()
        cache = Mock()
        folder = _folder(
            local_storage=local, session_storage=session, history=history, cache=cache
        )
        folder._indexeddb_databases = {"example.com": idb}
        folder.close()
        for store in (local, session, idb, history, cache):
            store.close.assert_called_once_with()

    def test_one_store_failing_does_not_leave_the_others_open(self):
        """A SQLite connection opened on another thread raises when closed here."""
        local = Mock()
        cache = Mock()
        idb = Mock()
        history = Mock()
        history.close.side_effect = RuntimeError("SQLite objects created in a thread")
        folder = _folder(local_storage=local, history=history, cache=cache)
        folder._indexeddb_databases = {"example.com": idb}

        with self.assertRaises(RuntimeError):
            folder.close()

        local.close.assert_called_once_with()
        cache.close.assert_called_once_with()
        idb.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
