"""Links in the evidence that lead out of it are reported, and never read."""

import json
import os
import pathlib
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import types
import unittest
from unittest import mock

from pyhindsight import utils
from pyhindsight.analysis import AnalysisSession
from pyhindsight.browsers.chrome import Chrome
from pyhindsight.browsers.firefox import Firefox
from pyhindsight.browsers.webbrowser import ARTIFACT_STATUS_FAILED, ParseFailures, ProcessingDisplay

OUTSIDE_URL = 'https://outside.example/'
INSIDE_URL = 'https://inside.example/'
CHROME_TIME = 13350000000000000


def make_history(path, url):
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.executescript('''
        CREATE TABLE urls(id INTEGER PRIMARY KEY, url, title, visit_count, typed_count,
                          last_visit_time, hidden, favicon_id);
        CREATE TABLE visits(id INTEGER PRIMARY KEY, url, visit_time, from_visit, transition,
                            segment_id, is_indexed, visit_duration);''')
    con.execute('INSERT INTO urls VALUES (1, ?, ?, 1, 0, ?, 0, 0)', (url, 'Invented', CHROME_TIME))
    con.execute('INSERT INTO visits VALUES (1, 1, ?, 0, 0, 0, 0, 0)', (CHROME_TIME,))
    con.commit()
    con.close()


def make_bookmarks(path, url):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'roots': {'bookmark_bar': {
        'type': 'folder', 'name': 'bar', 'date_added': str(CHROME_TIME), 'children': [
            {'type': 'url', 'name': 'Invented', 'url': url, 'date_added': str(CHROME_TIME)}]}}}),
        encoding='utf-8')


class LinkTestCase(unittest.TestCase):
    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.evidence = self.root / 'evidence'
        self.profile = self.evidence / 'User Data' / 'Default'
        self.profile.mkdir(parents=True)
        self.outside = self.root / 'examiner'
        self.outside.mkdir()

    def link(self, at, target, directory=False):
        """Make a link at `at`; a junction when Windows won't allow a symbolic link."""
        at.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.symlink(target, at, target_is_directory=directory)
        except OSError:
            if not directory or os.name != 'nt':
                self.skipTest('symbolic links cannot be created here')
            self.junction(at, target)

    @staticmethod
    def junction(at, target):
        subprocess.run(['cmd', '/c', 'mklink', '/J', str(at), str(target)],
                       check=True, capture_output=True)

    def run_session(self, input_path=None, **kwargs):
        session = AnalysisSession(input_path=str(input_path or self.evidence), **kwargs)
        session.progress_mode = 'none'
        self.assertTrue(session.run())
        return session

    def result(self, session, key):
        (results,) = session.artifact_results.values()
        return results[key]

    def assert_not_read(self, session, key, link):
        result = self.result(session, key)
        self.assertEqual(ARTIFACT_STATUS_FAILED, result.status)
        self.assertIsNone(result.count)
        self.assertIn(f'{link} is a link to ', result.detail)
        self.assertIn('outside the input folder', result.detail)

    @staticmethod
    def urls(session):
        return {item.url for item in session.parsed_artifacts if getattr(item, 'url', None)}


class TestChrome(LinkTestCase):
    def test_a_linked_database_is_reported_and_the_rest_is_parsed(self):
        make_history(self.outside / 'History', OUTSIDE_URL)
        self.link(self.profile / 'History', self.outside / 'History')
        make_bookmarks(self.profile / 'Bookmarks', INSIDE_URL)
        session = self.run_session()
        self.assertEqual({INSIDE_URL}, self.urls(session))
        self.assert_not_read(session, 'History', self.profile / 'History')

    def test_a_linked_json_file_is_reported(self):
        make_history(self.profile / 'History', INSIDE_URL)
        make_bookmarks(self.outside / 'Bookmarks', OUTSIDE_URL)
        self.link(self.profile / 'Bookmarks', self.outside / 'Bookmarks')
        session = self.run_session()
        self.assertEqual({INSIDE_URL}, self.urls(session))
        self.assert_not_read(session, 'Bookmarks', self.profile / 'Bookmarks')

    def test_a_linked_sidecar_stops_the_database(self):
        make_history(self.profile / 'History', INSIDE_URL)
        (self.outside / 'wal').write_bytes(b'')
        self.link(self.profile / 'History-wal', self.outside / 'wal')
        session = self.run_session()
        self.assertEqual(set(), self.urls(session))
        self.assert_not_read(session, 'History', self.profile / 'History-wal')

    def test_a_linked_directory_is_reported(self):
        make_history(self.profile / 'History', INSIDE_URL)
        (self.outside / 'leveldb').mkdir()
        self.link(self.profile / 'Local Storage', self.outside, directory=True)
        session = self.run_session()
        self.assert_not_read(session, 'Local Storage', self.profile / 'Local Storage')

    def test_a_link_inside_a_directory_is_found(self):
        make_history(self.profile / 'History', INSIDE_URL)
        link = self.profile / 'Local Storage' / 'leveldb' / 'nested'
        self.link(link, self.outside, directory=True)
        self.assert_not_read(self.run_session(), 'Local Storage', link)

    def test_a_folder_that_cannot_be_checked_fails_alone(self):
        make_history(self.profile / 'History', INSIDE_URL)
        (self.profile / 'Local Storage' / 'leveldb').mkdir(parents=True)
        scan = utils.outside_links

        def unreadable(path, *args):
            if 'Local Storage' in path:
                raise PermissionError(13, 'Invented: entry cannot be read')
            return scan(path, *args)

        with mock.patch.object(utils, 'outside_links', unreadable):
            session = self.run_session()
        self.assertEqual({INSIDE_URL}, self.urls(session))
        result = self.result(session, 'Local Storage')
        self.assertEqual(ARTIFACT_STATUS_FAILED, result.status)
        self.assertIn('could not be checked for links', result.detail)

    def test_a_linked_network_folder_is_reported(self):
        make_history(self.profile / 'History', INSIDE_URL)
        for target in (self.outside, self.root / 'missing'):
            with self.subTest(target=target.name):
                self.link(self.profile / 'Network', target, directory=True)
                session = self.run_session()
                self.assertEqual({INSIDE_URL}, self.urls(session))
                for key in ('Cookies', 'HSTS'):
                    self.assert_not_read(session, key, self.profile / 'Network')
                link = self.profile / 'Network'
                link.unlink() if link.is_symlink() else os.rmdir(link)

    def test_the_copies_beside_a_linked_network_folder_are_parsed(self):
        make_history(self.profile / 'History', INSIDE_URL)
        con = sqlite3.connect(self.profile / 'Cookies')
        con.execute('CREATE TABLE cookies(host_key, invented_column)')
        con.close()
        (self.profile / 'TransportSecurity').write_text('{"version": 2, "sts": []}', encoding='utf-8')
        self.link(self.profile / 'Network', self.outside, directory=True)
        with mock.patch.object(Chrome, 'get_cookies', autospec=True, side_effect=self.cookies) as get_cookies, \
                mock.patch.object(Chrome, 'determine_version', autospec=True,
                                  side_effect=Chrome.determine_version) as determine_version:
            session = self.run_session()
        self.assertEqual([str(self.profile)], [utils.short_path(call.args[1]) for call in get_cookies.call_args_list])
        for key in ('Cookies', 'HSTS'):
            self.assertNotEqual(ARTIFACT_STATUS_FAILED, self.result(session, key).status)
            self.assert_not_read(session, f'Network {key}', self.profile / 'Network')
        # Its columns count towards the version, too.
        browser = determine_version.call_args.args[0]
        self.assertIn('invented_column', browser.structure['Cookies']['cookies'])

    @staticmethod
    def cookies(browser, path, database, version):
        return 0

    @unittest.skipUnless(hasattr(os, 'mkfifo'), 'named pipes need POSIX')
    def test_a_named_pipe_in_network_is_not_opened(self):
        for name in ('TransportSecurity', 'Cookies', 'Cookies-wal'):
            with self.subTest(name):
                network = self.profile / 'Network'
                shutil.rmtree(network, ignore_errors=True)
                network.mkdir()
                for plain in {'Cookies', 'TransportSecurity'} - {name}:
                    (network / plain).write_bytes(b'')
                os.mkfifo(network / name)
                browser = Chrome(str(self.profile))
                found = []
                worker = threading.Thread(target=lambda: found.append(browser._list_network(str(network))),
                                          daemon=True)
                worker.start()
                worker.join(10)
                self.assertFalse(worker.is_alive(), 'waited on the named pipe')
                self.assertEqual({name.split('-')[0]}, found[0][1])

    def test_an_unreadable_sidecar_in_network_keeps_the_copy_beside_it(self):
        network = self.profile / 'Network'
        network.mkdir()
        for name in ('Cookies', 'Cookies-wal', 'TransportSecurity'):
            (network / name).write_bytes(b'')
        real_open = open

        def denied(path, *args, **kwargs):
            if str(path).endswith('Cookies-wal'):
                raise PermissionError(13, 'Permission denied', str(path))
            return real_open(path, *args, **kwargs)

        with mock.patch('builtins.open', denied):
            _, refused = Chrome(str(self.profile))._list_network(str(network))
        self.assertEqual({'Cookies'}, refused)

    def test_files_in_a_network_folder_that_cannot_be_listed_are_partial(self):
        self.make_network_and_copies()
        network = utils.short_path(str(self.profile / 'Network'))
        real = {name: getattr(os, name) for name in ('listdir', 'scandir')}

        def denied(name):
            def call(path='.'):
                if utils.short_path(str(path)) == network:
                    raise PermissionError(13, 'Permission denied', str(path))
                return real[name](path)
            return call

        with mock.patch.object(os, 'listdir', denied('listdir')), mock.patch.object(os, 'scandir', denied('scandir')):
            browser = self.browser()
        self.assert_copies_parsed(browser, keys=())
        for key in ('Cookies', 'HSTS'):
            self.assertEqual(0, browser.artifact_results[key].count)
            network_result = browser.artifact_results[f'Network {key}']
            self.assertTrue(network_result.is_partial)
            self.assertIn(f'{network} could not be read', network_result.detail)

    def test_sync_metadata_names_a_file_that_is_not_json(self):
        browser = Chrome(str(self.profile))
        (self.outside / 'History').write_bytes(b'')
        self.link(self.profile / 'History', self.outside / 'History')
        (self.profile / 'Bookmarks').write_text('{invented', encoding='utf-8')
        self.assertIsNone(browser.get_sync_metadata_files(str(self.profile), ['History', 'Bookmarks']))
        self.assertIn(f'{self.profile / "History"} is a link to ', browser.last_open_failure[1])
        self.assertIn('could not be read as JSON', browser.last_open_failure[1])

    def test_a_history_with_a_linked_sidecar_does_not_hide_other_history(self):
        make_history(self.profile / 'History', OUTSIDE_URL)
        sqlite3.connect(self.profile / 'places.sqlite').close()
        (self.outside / 'wal').write_bytes(b'')
        self.link(self.profile / 'History-wal', self.outside / 'wal')
        nested = self.evidence / 'History'
        make_history(nested, INSIDE_URL)
        self.link(self.evidence / 'History-wal', self.outside / 'wal')
        session = AnalysisSession(input_path=str(self.evidence))
        session.find_browser_profiles(str(self.evidence))
        self.assertEqual('Firefox', session.detected_profile_families[str(self.profile)])
        self.assertIn(str(self.evidence), session.detected_profile_families)

    def make_network_and_copies(self):
        make_history(self.profile / 'History', INSIDE_URL)
        for folder in (self.profile, self.profile / 'Network'):
            folder.mkdir(exist_ok=True)
            con = sqlite3.connect(folder / 'Cookies')
            con.execute(f'CREATE TABLE cookies(host_key, {folder.name.lower()}_column)')
            con.close()
            (folder / 'TransportSecurity').write_text('{"version": 2, "sts": []}', encoding='utf-8')

    def browser(self):
        browser = Chrome(str(self.profile))
        browser.progress_mode = 'none'
        with mock.patch.object(Chrome, 'get_cookies', autospec=True, side_effect=self.read_cookies):
            browser.process()
        return browser

    @staticmethod
    def read_cookies(browser, path, database, version):
        con = utils.open_sqlite_db(browser, path, database)
        if not con:
            return None
        con.close()
        return 0

    def assert_copies_parsed(self, browser, keys=('Cookies', 'HSTS')):
        for key in keys:
            self.assertEqual(0, browser.artifact_results[key].count)
            self.assertEqual(ARTIFACT_STATUS_FAILED, browser.artifact_results[f'Network {key}'].status)
        self.assertIn('default_column', browser.structure['Cookies']['cookies'])

    def test_a_network_folder_that_cannot_be_listed_does_not_end_the_run(self):
        self.make_network_and_copies()
        network = utils.short_path(str(self.profile / 'Network'))
        real = {name: getattr(os, name) for name in ('listdir', 'scandir')}

        def denied(name):
            def call(path='.'):
                if utils.short_path(str(path)).startswith(network):
                    raise PermissionError(13, 'Permission denied', str(path))
                return real[name](path)
            return call

        real_open = open

        def denied_open(path, *args, **kwargs):
            if utils.short_path(str(path)).startswith(network):
                raise PermissionError(13, 'Permission denied', str(path))
            return real_open(path, *args, **kwargs)

        with mock.patch.object(os, 'listdir', denied('listdir')), mock.patch.object(os, 'scandir', denied('scandir')), \
                mock.patch('builtins.open', denied_open), \
                mock.patch.object(shutil, 'copyfile', side_effect=self.copy_unless(network)):
            browser = self.browser()
        self.assert_copies_parsed(browser)
        for key in ('Network Cookies', 'Network HSTS'):
            self.assertIn('Permission denied', browser.artifact_results[key].detail)

    @staticmethod
    def copy_unless(folder):
        real = shutil.copyfile

        def copy(source, target):
            if utils.short_path(str(source)).startswith(folder):
                raise PermissionError(13, 'Permission denied', str(source))
            return real(source, target)
        return copy

    def test_the_copies_beside_linked_network_files_are_parsed(self):
        for name, key in (('Cookies', 'Cookies'), ('Cookies-wal', 'Cookies'), ('TransportSecurity', 'HSTS')):
            with self.subTest(name):
                shutil.rmtree(self.profile)
                self.profile.mkdir()
                self.make_network_and_copies()
                at = self.profile / 'Network' / name
                at.unlink(missing_ok=True)
                (self.outside / name).write_bytes(b'')
                self.link(at, self.outside / name)
                browser = self.browser()
                self.assertEqual(0, browser.artifact_results[key].count)
                self.assertIn(f'{at} is a link to ', browser.artifact_results[f'Network {key}'].detail)
                if key == 'Cookies':
                    self.assertIn('default_column', browser.structure['Cookies']['cookies'])

    def test_a_linked_sidecar_of_a_file_that_has_none_is_ignored(self):
        make_history(self.profile / 'History', INSIDE_URL)
        make_bookmarks(self.profile / 'Bookmarks', INSIDE_URL + 'kept')
        (self.outside / 'wal').write_bytes(b'')
        self.link(self.profile / 'Bookmarks-wal', self.outside / 'wal')
        self.assertEqual({INSIDE_URL, INSIDE_URL + 'kept'}, self.urls(self.run_session()))

    def test_sync_metadata_with_one_unreadable_file_is_partial(self):
        # Sync metadata collects failures inside the driver's own collection.
        (self.profile / 'History').mkdir()
        make_bookmarks(self.profile / 'Bookmarks', INSIDE_URL)
        browser = Chrome(str(self.profile))
        browser.progress_mode = 'none'
        browser.process()
        result = browser.artifact_results['Sync metadata']
        self.assertNotIn('parser error', result.detail or '')
        self.assertEqual((0, 1), (result.count, result.unparsed_sources))
        self.assertEqual([], ParseFailures._collecting)

    @unittest.skipUnless(hasattr(os, 'mkfifo'), 'named pipes need POSIX')
    def test_a_named_pipe_for_hsts_is_not_opened(self):
        os.mkfifo(self.profile / 'TransportSecurity')
        browser = Chrome(str(self.profile))
        found = []
        worker = threading.Thread(target=lambda: found.append(
            browser.get_transport_security(str(self.profile), 'TransportSecurity')), daemon=True)
        worker.start()
        worker.join(10)
        self.assertFalse(worker.is_alive(), 'waited on the named pipe')
        self.assertEqual([None], found)
        self.assertIn('not a regular file', browser.last_open_failure[1])

    def test_every_unread_sync_metadata_file_is_named(self):
        browser = Chrome(str(self.profile))
        for name in ('History', 'Bookmarks'):
            (self.outside / name).write_bytes(b'')
            self.link(self.profile / name, self.outside / name)
        self.assertIsNone(browser.get_sync_metadata_files(str(self.profile), ['History', 'Bookmarks']))
        for name in ('History', 'Bookmarks'):
            self.assertIn(f'{self.profile / name} is a link to ', browser.last_open_failure[1])

    def test_an_unreadable_history_does_not_hide_other_profiles(self):
        make_history(self.profile / 'History', INSIDE_URL)
        make_history(self.outside / 'History', OUTSIDE_URL)
        for target in (self.root / 'missing', self.outside / 'History'):
            with self.subTest(target=target.name):
                self.link(self.evidence / 'History', target)
                session = self.run_session()
                self.assertEqual({str(self.evidence), str(self.profile)}, set(session.profile_paths))
                self.assertEqual({INSIDE_URL}, self.urls(session))
                (self.evidence / 'History').unlink()

    def test_an_unreadable_chrome_history_does_not_hide_firefox(self):
        sqlite3.connect(self.profile / 'places.sqlite').close()
        make_history(self.outside / 'History', OUTSIDE_URL)
        for target in (self.root / 'missing', self.outside / 'History'):
            with self.subTest(target=target.name):
                self.link(self.profile / 'History', target)
                session = AnalysisSession(input_path=str(self.evidence))
                session.find_browser_profiles(str(self.evidence))
                self.assertEqual({str(self.profile): 'Firefox'}, session.detected_profile_families)
                (self.profile / 'History').unlink()

    def test_preferences_linked_into_the_cache_folder_name_the_browser(self):
        make_history(self.profile / 'History', INSIDE_URL)
        (self.outside / 'Preferences').write_text('{"brave": {}}', encoding='utf-8')
        self.link(self.profile / 'Preferences', self.outside / 'Preferences')
        session = AnalysisSession(input_path=str(self.evidence), cache_path=str(self.outside))
        session.find_browser_profiles(str(self.evidence))
        self.assertEqual(['Brave'], list(session.detected_profile_families.values()))

    def test_an_unreadable_network_folder_does_not_end_the_run(self):
        make_history(self.profile / 'History', INSIDE_URL)
        (self.profile / 'Network').write_bytes(b'')
        session = self.run_session()
        self.assertEqual({INSIDE_URL}, self.urls(session))
        for key in ('Cookies', 'HSTS'):
            self.assertEqual(ARTIFACT_STATUS_FAILED, self.result(session, key).status)

    def test_a_link_to_a_missing_file_still_marks_the_profile(self):
        self.link(self.profile / 'History', self.root / 'missing' / 'History')
        session = self.run_session()
        self.assertFalse(session.used_input_path_as_profile)
        self.assert_not_read(session, 'History', self.profile / 'History')

    def test_a_link_that_stays_in_the_input_is_followed(self):
        make_history(self.evidence / 'moved' / 'kept', INSIDE_URL)
        self.link(self.profile / 'History', self.evidence / 'moved' / 'kept')
        self.assertEqual({INSIDE_URL}, self.urls(self.run_session()))
        # With only the profile as the input, the same link leaves it.
        session = self.run_session(self.profile)
        self.assertEqual(set(), self.urls(session))
        self.assert_not_read(session, 'History', self.profile / 'History')

    def test_the_input_itself_may_be_a_link(self):
        make_history(self.profile / 'History', INSIDE_URL)
        make_bookmarks(self.profile / 'kept', INSIDE_URL + 'kept')
        self.link(self.profile / 'Bookmarks', self.profile / 'kept')
        for name, target in (('to-profile', self.profile), ('to-evidence', self.evidence)):
            with self.subTest(name):
                self.link(self.root / name, target, directory=True)
                self.assertEqual({INSIDE_URL, INSIDE_URL + 'kept'},
                                 self.urls(self.run_session(self.root / name)))

    def test_preferences_outside_do_not_name_the_browser(self):
        make_history(self.profile / 'History', INSIDE_URL)
        (self.outside / 'Preferences').write_text('{"brave": {}}', encoding='utf-8')
        self.link(self.profile / 'Preferences', self.outside / 'Preferences')
        session = self.run_session()
        self.assertEqual(['Chrome'], list(session.detected_profile_families.values()))
        self.assert_not_read(session, 'Preferences', self.profile / 'Preferences')

    def test_a_linked_folder_is_not_searched_for_profiles(self):
        make_history(self.profile / 'History', INSIDE_URL)
        make_history(self.outside / 'Default' / 'History', OUTSIDE_URL)
        self.link(self.evidence / 'AppData', self.outside, directory=True)
        with self.assertLogs('pyhindsight.analysis', 'INFO') as logs:
            session = self.run_session()
        self.assertEqual({INSIDE_URL}, self.urls(session))
        self.assertTrue(any('Not searched for profiles' in line for line in logs.output))
        self.assertTrue(any(line.startswith('WARNING') and '1 linked folder(s)' in line for line in logs.output))

    @unittest.skipUnless(os.name == 'nt', 'junctions are a Windows feature')
    def test_a_junction_is_a_link(self):
        make_history(self.profile / 'History', INSIDE_URL)
        make_history(self.outside / 'Default' / 'History', OUTSIDE_URL)
        self.junction(self.evidence / 'Local Settings', self.outside)
        self.junction(self.evidence / 'loop', self.evidence)
        self.assertTrue(utils.is_link(str(self.evidence / 'loop')))
        session = self.run_session()
        self.assertEqual([str(self.profile)], session.profile_paths)


class TestFirefox(LinkTestCase):
    def setUp(self):
        super().setUp()
        sqlite3.connect(self.profile / 'places.sqlite').close()

    def test_linked_storage_is_reported(self):
        for target in (self.outside, self.root / 'missing'):
            with self.subTest(target=target.name):
                self.link(self.profile / 'storage', target, directory=True)
                (self.outside / 'default').mkdir(exist_ok=True)
                session = self.run_session()
                for key in ('Local Storage', 'IndexedDB', 'Cache API'):
                    self.assert_not_read(session, key, self.profile / 'storage')
                link = self.profile / 'storage'
                link.unlink() if link.is_symlink() else os.rmdir(link)

    def test_a_link_in_one_kind_of_storage_leaves_the_others(self):
        site = self.profile / 'storage' / 'default' / 'https+++inside.example'
        for name in ('ls', 'idb', 'cache'):
            (site / name).mkdir(parents=True)
        for name, key in (('ls', 'Local Storage'), ('idb', 'IndexedDB'), ('cache', 'Cache API')):
            with self.subTest(name):
                link = site / name / 'invented'
                self.link(link, self.outside, directory=True)
                session = self.run_session()
                self.assert_not_read(session, key, link)
                for other in {'Local Storage', 'IndexedDB', 'Cache API'} - {key}:
                    self.assertEqual(0, self.result(session, other).count)
                link.unlink() if link.is_symlink() else os.rmdir(link)

    def test_a_storage_folder_that_cannot_be_listed_is_reported(self):
        folder = self.profile / 'storage' / 'default' / 'https+++inside.example' / 'ls'
        folder.mkdir(parents=True)
        scandir = os.scandir

        def denied(path='.'):
            if utils.short_path(str(path)) == str(folder):
                raise PermissionError(13, 'Permission denied', str(path))
            return scandir(path)

        with mock.patch.object(os, 'scandir', denied):
            session = self.run_session()
        result = self.result(session, 'Local Storage')
        self.assertTrue(result.is_partial)
        self.assertEqual(1, result.unparsed_sources)
        self.assertIn(f'{folder} could not be read', result.detail)
        self.assertFalse(self.result(session, 'IndexedDB').is_partial)

    def test_each_unreadable_folder_counts_once(self):
        storage = self.profile / 'storage' / 'default'
        for origin in ('https+++one.example', 'https+++two.example', 'https+++three.example'):
            (storage / origin / 'ls').mkdir(parents=True)
        sqlite3.connect(storage / 'https+++three.example' / 'ls' / 'data.sqlite').close()
        denied_folders = {utils.short_path(str(storage / origin / 'ls'))
                          for origin in ('https+++one.example', 'https+++two.example')}
        scandir = os.scandir

        def denied(path='.'):
            if utils.short_path(str(path)) in denied_folders:
                raise PermissionError(13, 'Permission denied', str(path))
            return scandir(path)

        with mock.patch.object(os, 'scandir', denied):
            result = self.result(self.run_session(), 'Local Storage')
        self.assertEqual(3, result.unparsed_sources)

    def test_a_folder_the_parser_reports_is_not_counted_again(self):
        base = str(self.profile)
        for name in (str(self.profile / 'Local Storage' / 'leveldb'), 'abcdefghijklmnop',
                     'https+++in.example/ls/data.sqlite'):
            with self.subTest(name):
                folder = {'abcdefghijklmnop': self.profile / 'Extensions' / 'abcdefghijklmnop' / '1.0_0',
                          'https+++in.example/ls/data.sqlite': self.profile / 'storage' / 'default'
                          / 'https+++in.example' / 'ls'}.get(name, self.profile / 'Local Storage' / 'leveldb')
                self.assertTrue(ProcessingDisplay._reported(str(folder), [name], base))
        self.assertFalse(ProcessingDisplay._reported(
            str(self.profile / 'storage' / 'default' / 'https+++one.example' / 'ls'),
            ['https+++three.example/ls/data.sqlite'], base))
        # Not the profile's own folders, which a parser may name for another reason.
        self.assertFalse(ProcessingDisplay._reported(str(self.profile / 'Cache'), ['Default'], base))

    def test_a_linked_compatibility_ini_does_not_give_the_version(self):
        (self.outside / 'compatibility.ini').write_text(
            '[Compatibility]\nLastVersion=140.0_20250101000000/20250101000000\n', encoding='utf-8')
        browser = Firefox(str(self.profile))
        self.link(self.profile / 'compatibility.ini', self.outside / 'compatibility.ini')
        with self.assertLogs('pyhindsight.browsers.firefox', 'WARNING') as logs:
            self.assertIsNone(browser._last_version(str(self.profile)))
        self.assertIn('outside the input folder', '\n'.join(logs.output))

    def test_a_linked_session_backup_folder_is_reported(self):
        self.link(self.profile / 'sessionstore-backups', self.outside, directory=True)
        self.assert_not_read(self.run_session(), 'Sessions', self.profile / 'sessionstore-backups')

    def test_a_linked_cache_is_reported(self):
        self.link(self.profile / 'cache2', self.root / 'missing', directory=True)
        self.assert_not_read(self.run_session(), 'Cache', self.profile / 'cache2')

    def test_a_cache_folder_given_separately_may_be_linked_to(self):
        (self.outside / 'cache2' / 'entries').mkdir(parents=True)
        self.link(self.profile / 'cache2', self.outside / 'cache2', directory=True)
        session = self.run_session(cache_path=str(self.outside / 'cache2'))
        self.assertEqual(0, self.result(session, 'Cache').count)

    def test_the_lock_link_firefox_leaves_is_no_failure(self):
        self.link(self.profile / 'lock', pathlib.Path('127.0.1.1:+1234'))
        session = self.run_session()
        (results,) = session.artifact_results.values()
        self.assertFalse([r for r in results.values() if 'is a link to' in (r.detail or '')])


class TestSafari(LinkTestCase):
    def setUp(self):
        super().setUp()
        self.profile = self.evidence / 'Users' / 'tester' / 'Library' / 'Safari'
        shutil.rmtree(self.evidence)
        self.profile.mkdir(parents=True)

    @staticmethod
    def make_safari(path, url):
        path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(path)
        con.executescript('''
            CREATE TABLE history_items(id INTEGER PRIMARY KEY, url TEXT, visit_count INTEGER);
            CREATE TABLE history_visits(id INTEGER PRIMARY KEY, history_item INTEGER,
                                        visit_time REAL, title TEXT);''')
        con.execute('INSERT INTO history_items VALUES (1, ?, 1)', (url,))
        con.execute("INSERT INTO history_visits VALUES (1, 1, 727005600.25, 'Invented')")
        con.commit()
        con.close()

    def test_a_linked_database_is_reported(self):
        self.make_safari(self.outside / 'History.db', OUTSIDE_URL)
        self.link(self.profile / 'History.db', self.outside / 'History.db')
        session = self.run_session()
        self.assertEqual(set(), self.urls(session))
        self.assert_not_read(session, 'History.db', self.profile / 'History.db')

    def test_a_linked_sidecar_stops_the_database(self):
        self.make_safari(self.profile / 'History.db', INSIDE_URL)
        (self.outside / 'wal').write_bytes(b'')
        self.link(self.profile / 'History.db-wal', self.outside / 'wal')
        session = self.run_session()
        self.assertEqual(set(), self.urls(session))
        self.assert_not_read(session, 'History.db', self.profile / 'History.db-wal')

    def test_a_link_to_a_missing_file_still_marks_the_profile(self):
        self.link(self.profile / 'History.db', self.outside / 'gone.db')
        self.assert_not_read(self.run_session(), 'History.db', self.profile / 'History.db')

    def test_a_link_that_stays_in_the_input_is_followed(self):
        # Needs the whole input folder as the limit, not only the Safari folder.
        self.make_safari(self.evidence / 'elsewhere' / 'kept.db', INSIDE_URL)
        self.link(self.profile / 'History.db', self.evidence / 'elsewhere' / 'kept.db')
        self.assertEqual({INSIDE_URL}, self.urls(self.run_session()))


class TestScan(LinkTestCase):
    def test_a_loop_inside_the_evidence_ends(self):
        (self.profile / 'Cache').mkdir()
        self.link(self.profile / 'Cache' / 'up', self.profile, directory=True)
        self.assertEqual([], utils.outside_links(str(self.profile / 'Cache'), [str(self.evidence)]))

    def test_a_link_to_itself_is_passed_over(self):
        (self.profile / 'Cache').mkdir()
        self.link(self.profile / 'Cache' / 'self', self.profile / 'Cache' / 'self')
        self.assertEqual([], utils.outside_links(str(self.profile / 'Cache'), [str(self.evidence)]))

    def test_links_reached_through_a_link_inside_the_evidence_are_found(self):
        self.link(self.evidence / 'moved' / 'out', self.outside, directory=True)
        self.link(self.profile / 'Cache', self.evidence / 'moved', directory=True)
        ((link, target),) = utils.outside_links(str(self.profile / 'Cache'), [str(self.evidence)])
        self.assertEqual('out', os.path.basename(link))
        self.assertEqual(os.path.realpath(self.outside), os.path.realpath(target))

    def test_a_folder_named_like_the_input_is_outside(self):
        beside = self.root / 'evidence-copy'
        beside.mkdir()
        self.link(self.profile / 'Cache', beside, directory=True)
        self.assertEqual(1, len(utils.outside_links(str(self.profile / 'Cache'), [str(self.evidence)])))

    def test_a_cache_folder_below_a_link_does_not_allow_what_is_beside_it(self):
        (self.outside / 'cache').mkdir()
        self.link(self.profile / 'Network', self.outside, directory=True)
        network = self.profile / 'Network'
        roots = [str(self.evidence), str(network / 'cache')]
        for path in (network, network / 'Cookies'):
            for order in (roots, roots[::-1]):
                link, _ = utils.outside_link(str(path), order)
                self.assertEqual(str(network), utils.short_path(link))
        self.assertIsNone(utils.outside_link(str(network / 'cache' / 'index'), roots))

    def test_a_link_too_long_to_follow_is_not_read(self):
        with mock.patch.object(utils, 'is_link', return_value=True), \
                mock.patch.object(utils.os.path, 'realpath', side_effect=RecursionError):
            found = utils.outside_link(str(self.profile / 'Preferences'), [str(self.profile)])
        self.assertIn('could not be followed', utils.describe_outside_link(*found))

    def checked(self, path, roots):
        """The paths outside_link() looks at, in order."""
        with mock.patch.object(utils, 'is_link', return_value=False) as is_link:
            self.assertIsNone(utils.outside_link(path, roots))
        return [utils.short_path(call.args[0]) for call in is_link.call_args_list]

    def test_links_above_an_unrelated_folder_are_this_computers_own(self):
        # As /var is on macOS, a link to /private/var.
        top = pathlib.Path(self.root.anchor)
        path = str(top / 'var' / 'case' / 'History')
        self.assertEqual([path], self.checked(path, [str(top / 'elsewhere' / 'profile')]))

    def test_a_path_beside_the_evidence_is_checked_below_the_folder_they_share(self):
        top = pathlib.Path(self.root.anchor) / 'image' / 'user'
        path = top / 'Local' / 'cache2'
        self.assertEqual([str(top / 'Local'), str(path)],
                         self.checked(str(path), [str(top / 'Roaming' / 'profile')]))

    def test_the_top_of_a_disk_can_be_the_evidence(self):
        # As for an image mounted as a drive.
        top = pathlib.Path(self.root.anchor)
        self.assertEqual([str(top / 'Users'), str(top / 'Users' / 'History')],
                         self.checked(str(top / 'Users' / 'History'), [str(top)]))


class TestOpenDatabase(LinkTestCase):
    def test_a_caller_without_evidence_roots_is_held_to_the_folder_it_names(self):
        make_history(self.outside / 'History', OUTSIDE_URL)
        self.link(self.profile / 'History', self.outside / 'History')
        browser = types.SimpleNamespace(last_open_failure=None)
        self.assertIsNone(utils.open_sqlite_db(browser, str(self.profile), 'History'))
        self.assertIn('outside the input folder', browser.last_open_failure[1])


if __name__ == '__main__':
    unittest.main()
