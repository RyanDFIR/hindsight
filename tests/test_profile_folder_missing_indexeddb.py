"""get_indexeddb on a profile without IndexedDB reports the host as unknown.

`missing_data_ok=True` is documented as "if a data store cannot be located then
trying to access that data yields no results". For IndexedDB the folder being
absent left `_indexeddb_databases` as None, and `get_indexeddb` checked
membership on it, so the caller got `TypeError: argument of type 'NoneType' is
not iterable` instead of the KeyError every other unknown host produces.
"""

import pathlib
import tempfile
import unittest

from pyhindsight.lib.ccl_chromium_reader.ccl_chromium_profile_folder import (
    ChromiumProfileFolder,
)


class TestMissingIndexedDbFolder(unittest.TestCase):
    def test_an_absent_folder_makes_every_host_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = ChromiumProfileFolder(pathlib.Path(tmp), missing_data_ok=True)
            try:
                self.assertEqual(list(folder.iter_indexeddb_hosts()), [])
                with self.assertRaises(KeyError):
                    folder.get_indexeddb("example.com")
            finally:
                folder.close()

    def test_without_missing_data_ok_the_constructor_still_refuses(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(NotADirectoryError):
            ChromiumProfileFolder(pathlib.Path(tmp))


if __name__ == "__main__":
    unittest.main()
