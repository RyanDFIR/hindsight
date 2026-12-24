import datetime
import io
import json
import os
import shutil
import sqlite3
import tempfile
import types
import unittest

import openpyxl

from pyhindsight.analysis import AnalysisSession, HindsightEncoder
from pyhindsight.browsers.chrome import Chrome

UTC = datetime.timezone.utc
INSTALLED = 'aapocclcgogkmnckokdopfmhonfmgoek'
REMOVED = 'hoklmmgfnpapgjgcpechhaamimifchmp'
VISITED = 'inhcgfpbfdjbjogdfjbclgolkmhnooop'
MENTIONED = 'iaiigpefkbhgjcmcmffmfkpmhemdhdnj'
PDF_VIEWER = 'mhjfbmdgcfjbbpaeojofohoefgiehjai'
LEGACY = 'gighmmpiobklfepjocnamgkkbiglidom'
UNPARSED = 'cjpalhdlnbpafiamejdnhcphjbkeiagm'


def _url_item(url):
    # Only the URL matters here; the constructor wants a full History row.
    item = Chrome.URLItem.__new__(Chrome.URLItem)
    item.url = url
    return item


def _chrome(settings_read=True):
    chrome = Chrome(tempfile.gettempdir(), no_copy=True)
    # 'profile' has no Extensions folder, so the folder counts as checked.
    chrome.profile_path = 'profile'
    # UNPARSED is in Secure Preferences, but its entry there could not be parsed.
    chrome.extension_settings_ids = {INSTALLED, UNPARSED} if settings_read else None
    installed = Chrome.BrowserExtension(
        profile='profile', ext_id=INSTALLED, name='Slides', description=None, version='1.0',
        permissions=None, manifest='{}', in_secure_prefs=True)
    chrome._extensions_by_id[INSTALLED] = installed
    chrome._rebuild_installed_extensions()

    chrome.parsed_extension_data = [
        Chrome.ExtensionStorageItem('profile', INSTALLED, 'key', '"v"'),
        Chrome.ExtensionStorageItem('profile', REMOVED, 'alarms', '[]'),
        # A StateStore key that isn't '<id>.<key>' has no extension ID.
        Chrome.ExtensionStorageItem('profile', None, 'odd', '1'),
    ]
    chrome.parsed_extension_data[0].row_type = 'local extension settings'
    chrome.parsed_extension_data[1].row_type = 'extension state'
    chrome.parsed_extension_data[2].row_type = 'extension state'
    chrome.parsed_storage = [
        Chrome.LocalStorageItem('profile', f'chrome-extension://{REMOVED}/', 'k', 'v', 1, 'Live', 'ls'),
        Chrome.LocalStorageItem('profile', f'chrome-extension://{INSTALLED}', 'k', 'v', 2, 'Live', 'ls'),
        # Mentions in a value, or an origin that only starts like one, don't count.
        Chrome.LocalStorageItem('profile', 'https://example.com', 'k',
                                f'chrome-extension://{MENTIONED}/x.js', 3, 'Live', 'ls'),
        Chrome.LocalStorageItem('profile', f'chrome-extension://{MENTIONED}x', 'k', 'v', 4, 'Live', 'ls'),
        # Legacy .localstorage files and IndexedDB folders name the origin as a file name.
        Chrome.LocalStorageItem('profile', f'chrome-extension_{LEGACY}_0', 'k', 'v', 5, 'Live', 'ls'),
        Chrome.LocalStorageItem('profile', f'chrome-extension_{MENTIONED}_0x', 'k', 'v', 6, 'Live', 'ls'),
        Chrome.LocalStorageItem('profile', f'chrome-extension://{UNPARSED}/', 'k', 'v', 7, 'Live', 'ls'),
    ]
    chrome.parsed_artifacts = [
        Chrome.CacheItem('profile', f'chrome-extension://{REMOVED}/popup.js', None, None, None),
        _url_item(f'chrome-extension://{VISITED}/options.html'),
        _url_item(f'chrome-extension://{PDF_VIEWER}/index.html?https://example.com/a.pdf'),
    ]
    return chrome


def _by_id(chrome):
    return {ext.ext_id: ext for ext in chrome.installed_extensions['data']}


class TestFindExtensionDataWithoutInstall(unittest.TestCase):

    def test_an_extension_with_data_but_no_install_record_gets_a_row(self):
        chrome = _chrome()
        chrome.find_extension_data_without_install()
        ext = _by_id(chrome)[REMOVED]

        self.assertEqual('Data only', ext.source)
        self.assertEqual(['Cache', 'Extension State', 'Local Storage'], ext.data_found_in)
        self.assertIsNone(ext.name)
        self.assertEqual('profile', ext.profile)
        self.assertEqual(['History'], _by_id(chrome)[VISITED].data_found_in)

    def test_an_installed_extension_lists_its_data_and_keeps_its_source(self):
        chrome = _chrome()
        chrome.find_extension_data_without_install()
        ext = _by_id(chrome)[INSTALLED]

        self.assertEqual('Secure Prefs only', ext.source)
        self.assertEqual(['Local Extension Settings', 'Local Storage'], ext.data_found_in)
        self.assertEqual(1, list(_by_id(chrome)).count(INSTALLED))

    def test_a_mention_in_free_text_is_not_the_extensions_data(self):
        chrome = _chrome()
        chrome.find_extension_data_without_install()
        self.assertNotIn(MENTIONED, _by_id(chrome))
        self.assertEqual({INSTALLED, REMOVED, VISITED, PDF_VIEWER, LEGACY, UNPARSED}, set(_by_id(chrome)))

    def test_a_storage_origin_in_file_name_form_counts(self):
        chrome = _chrome()
        chrome.find_extension_data_without_install()
        ext = _by_id(chrome)[LEGACY]
        self.assertEqual('Data only', ext.source)
        self.assertEqual(['Local Storage'], ext.data_found_in)

    def test_an_extension_whose_settings_entry_failed_is_still_installed(self):
        chrome = _chrome()
        chrome.find_extension_data_without_install()
        self.assertEqual('Secure Prefs only', _by_id(chrome)[UNPARSED].source)

    def test_what_a_data_only_extension_could_do_is_unknown(self):
        chrome = _chrome()
        chrome.find_extension_data_without_install()
        ext = _by_id(chrome)[REMOVED]
        self.assertIsNone(ext.content_scripts)
        self.assertIsNone(ext.granted_api)
        self.assertIsNone(ext.granted_scriptable_host)
        self.assertEqual([], _by_id(chrome)[INSTALLED].content_scripts)

    def test_nothing_is_added_when_the_extensions_folder_was_not_read(self):
        # With --skip extensions, an extension only in Extensions/<id> would look removed.
        profile = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, profile, ignore_errors=True)
        os.mkdir(os.path.join(profile, 'Extensions'))
        chrome = _chrome()
        chrome.profile_path = profile
        chrome.find_extension_data_without_install()
        self.assertEqual([INSTALLED], list(_by_id(chrome)))

        chrome.extensions_dir_read = True
        chrome.find_extension_data_without_install()
        self.assertIn(REMOVED, _by_id(chrome))

    def test_a_chrome_component_is_named(self):
        chrome = _chrome()
        chrome.find_extension_data_without_install()
        ext = _by_id(chrome)[PDF_VIEWER]
        self.assertEqual('PDF Viewer (Chrome component)', ext.name)
        self.assertEqual('Data only', ext.source)

    def test_nothing_is_added_without_secure_preferences(self):
        # Without Chrome's list of installed extensions, every one would look removed.
        chrome = _chrome(settings_read=False)
        chrome.find_extension_data_without_install()
        self.assertEqual([INSTALLED], list(_by_id(chrome)))
        self.assertIsNone(_by_id(chrome)[INSTALLED].data_found_in)


class TestDataOnlyExtensionsInOutput(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        chrome = _chrome()
        chrome.find_extension_data_without_install()
        session = AnalysisSession()
        session.timezone = UTC
        session.installed_extensions = None
        session.absorb_browser_analysis('profile', types.SimpleNamespace(
            installed_extensions=chrome.installed_extensions, display_version='Chrome'))
        cls.session = session

    def _ext(self, ext_id):
        return next(e for e in self.session.installed_extensions['data'] if e.ext_id == ext_id)

    def test_jsonl_says_it_is_not_installed_and_where_the_data_is(self):
        record = json.loads(json.dumps(self._ext(REMOVED), cls=HindsightEncoder))
        self.assertEqual(f'{REMOVED} (not installed; data in Cache, Extension State, Local Storage)',
                         record['message'])
        self.assertEqual(['Cache', 'Extension State', 'Local Storage'], record['data_found_in'])

        self.assertNotIn('content_scripts', record)

        installed = json.loads(json.dumps(self._ext(INSTALLED), cls=HindsightEncoder))
        self.assertEqual('Slides (1.0)', installed['message'])

    def test_sqlite_has_where_the_data_is(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        path = os.path.join(directory, 'out.sqlite')
        self.session.generate_sqlite(path)

        con = sqlite3.connect(path)
        self.addCleanup(con.close)
        rows = dict(con.execute('SELECT ext_id, data_found_in FROM installed_extensions'))
        self.assertEqual(['Cache', 'Extension State', 'Local Storage'], json.loads(rows[REMOVED]))
        self.assertEqual(['Local Extension Settings', 'Local Storage'], json.loads(rows[INSTALLED]))

    def test_the_extensions_sheet_says_data_only_and_where(self):
        buffer = io.BytesIO()
        self.session.generate_excel(buffer)
        buffer.seek(0)
        sheet = openpyxl.load_workbook(buffer)['Extensions']
        header = next(row[0] for row in sheet.iter_rows(min_row=3, values_only=True)
                      if row[0] and row[0].startswith(f'{REMOVED} ({REMOVED})'))
        self.assertIn('Found in: Data only', header)
        self.assertIn('Data in: Cache, Extension State, Local Storage', header)

        column_b = [row[1] for row in sheet.iter_rows(min_row=3, values_only=True)]
        self.assertIn('(no manifest or settings recovered)', column_b)


if __name__ == '__main__':
    unittest.main()
