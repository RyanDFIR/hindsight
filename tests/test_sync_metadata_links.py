"""Sync metadata naming the record it is about, and records showing their sync state (#455)."""
import base64
import datetime
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

from pyhindsight import utils
from pyhindsight.browsers.chrome import Chrome
from pyhindsight.browsers.webbrowser import ParseFailures
from pyhindsight.lib.proto.components.sync.protocol.bookmark_model_metadata_pb2 import BookmarkModelMetadata
from pyhindsight.lib.proto.components.sync.protocol.entity_metadata_pb2 import EntityMetadata

UTC = datetime.timezone.utc
VISIT = datetime.datetime(2025, 3, 1, 12, 0, 0, 123457, tzinfo=UTC)
VISIT_US = (VISIT - utils.WEBKIT_EPOCH) // datetime.timedelta(microseconds=1)


def entity(deleted=False, sequence=0, acked=0, server_version=5):
    return EntityMetadata(client_tag_hash='hash', is_deleted=deleted, sequence_number=sequence,
                          acked_sequence_number=acked, server_version=server_version).SerializeToString()


class TestSyncEntityState(unittest.TestCase):

    def state(self, **fields):
        return Chrome.sync_entity_state(EntityMetadata.FromString(entity(**fields)))

    def test_states(self):
        self.assertEqual('synced', self.state())
        self.assertEqual('pending upload', self.state(sequence=2, acked=1))
        self.assertEqual('deleted', self.state(deleted=True))
        self.assertEqual('deleted, pending upload', self.state(deleted=True, sequence=1))
        # Never committed and no change waiting: there is nothing to say it is on the server.
        self.assertEqual('tracked', self.state(server_version=-1))
        # A new entity before its first commit: one local change, server_version still -1.
        self.assertEqual('pending upload', self.state(sequence=1, server_version=-1))
        # Metadata that couldn't be read, such as encrypted password metadata.
        self.assertEqual('tracked', Chrome.sync_entity_state(None))


class _SyncedProfile(unittest.TestCase):

    def setUp(self):
        self.profile = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.profile)
        self.chrome = Chrome(self.profile, version=[130], no_copy=True, timezone=UTC)
        self.addCleanup(self.chrome.remove_temp_dir)

    def database(self, name, script, inserts):
        con = sqlite3.connect(os.path.join(self.profile, name))
        con.executescript(script)
        for sql, row in inserts:
            con.execute(sql, row)
        con.commit()
        con.close()

    def make_logins(self, name, logins, entities):
        """logins: (id, origin, username, never save); entities: (id, metadata)."""
        self.database(
            name,
            '''CREATE TABLE logins (id INTEGER PRIMARY KEY AUTOINCREMENT, origin_url, action_url, username_element,
                   username_value, password_element, password_value BLOB, date_created INTEGER,
                   date_last_used INTEGER, blacklisted_by_user INTEGER, times_used INTEGER);
               CREATE TABLE sync_entities_metadata (storage_key INTEGER PRIMARY KEY AUTOINCREMENT, metadata VARCHAR);''',
            [("INSERT INTO logins VALUES (?, ?, '', 'user', ?, 'pw', X'', ?, ?, ?, 2)",
              (login_id, origin, username, VISIT_US, VISIT_US, never_save))
             for login_id, origin, username, never_save in logins]
            + [('INSERT INTO sync_entities_metadata VALUES (?, ?)', row) for row in entities])

    def make_history(self):
        self.database(
            'History',
            '''CREATE TABLE urls (id INTEGER PRIMARY KEY, url, title, visit_count, typed_count, last_visit_time, hidden);
               CREATE TABLE visits (id INTEGER PRIMARY KEY, url, visit_time, from_visit, visit_duration, transition);
               CREATE TABLE visit_source (id INTEGER PRIMARY KEY, source INTEGER);
               CREATE TABLE typed_url_sync_metadata (storage_key INTEGER PRIMARY KEY NOT NULL, value BLOB);
               CREATE TABLE history_sync_metadata (storage_key INTEGER PRIMARY KEY NOT NULL, value BLOB);''',
            [('INSERT INTO urls VALUES (?, ?, ?, 1, 1, ?, 0)', (7, 'https://a.example/', 'A', VISIT_US)),
             ('INSERT INTO urls VALUES (?, ?, ?, 1, 0, ?, 0)', (8, 'https://b.example/', '', VISIT_US)),
             ('INSERT INTO visits VALUES (1, 7, ?, 0, 0, 1)', (VISIT_US,)),
             # A redirect's visits can share one time.
             ('INSERT INTO visits VALUES (2, 8, ?, 1, 0, 1)', (VISIT_US,)),
             ('INSERT INTO visits VALUES (3, 7, ?, 0, 0, 1)', (VISIT_US + 1,)),
             ('INSERT INTO typed_url_sync_metadata VALUES (7, ?)', (entity(),)),
             ('INSERT INTO typed_url_sync_metadata VALUES (99, ?)', (entity(),)),
             ('INSERT INTO history_sync_metadata VALUES (?, ?)', (VISIT_US, entity(sequence=1, server_version=-1))),
             ('INSERT INTO history_sync_metadata VALUES (?, ?)', (VISIT_US + 1, entity())),
             ('INSERT INTO history_sync_metadata VALUES (?, ?)', (VISIT_US + 2, entity()))])

    def make_bookmarks(self):
        metadata = BookmarkModelMetadata()
        for node_id, fields in ((1, {}), (5, {}), (6, {'sequence': 3, 'acked': 2})):
            metadata.bookmarks_metadata.add(id=node_id).metadata.CopyFrom(EntityMetadata.FromString(entity(**fields)))
        added = str(VISIT_US)
        with open(os.path.join(self.profile, 'Bookmarks'), 'w', encoding='utf-8') as f:
            json.dump({'roots': {'bookmark_bar': {
                'id': '1', 'type': 'folder', 'name': 'Bookmarks bar', 'children': [
                    {'id': '5', 'type': 'folder', 'name': 'Work', 'date_added': added, 'date_modified': added,
                     'children': [{'id': '6', 'type': 'url', 'name': 'Wiki', 'url': 'https://wiki.example/',
                                   'date_added': added}]}]}},
                'sync_metadata': base64.b64encode(metadata.SerializeToString()).decode()}, f)

    def metadata_rows(self, field='refers_to'):
        return {(os.path.basename(i.source_path), i.key): getattr(i, field)
                for i in self.chrome.parsed_sync_data if i.row_type == 'entity metadata'}


class TestRefersTo(_SyncedProfile):

    def test_logins(self):
        self.make_logins('Login Data', [(1, 'https://a.example/', 'alice', 0), (2, 'https://b.example/', '', 1),
                                        (3, 'https://c.example/', '', 0)],
                         [(1, entity()), (2, entity()), (3, entity()), (4, entity())])
        self.chrome.get_sync_metadata(self.profile, 'Login Data')
        self.assertEqual({
            ('Login Data', 'passwords-md-1'): 'Login for https://a.example/, username "alice"',
            ('Login Data', 'passwords-md-2'): '"Never save password" entry for https://b.example/',
            ('Login Data', 'passwords-md-3'): 'Login for https://c.example/, no username',
            # No record: left empty, not called deleted.
            ('Login Data', 'passwords-md-4'): None}, self.metadata_rows())
        # The parser fills its own fields; Interpretation stays for plugins.
        self.assertEqual({''}, {i.interpretation for i in self.chrome.parsed_sync_data})

    def test_logins_need_not_be_parsed(self):
        # The lookup is in the same file, so it doesn't depend on --only or parser order.
        self.make_logins('Login Data', [(1, 'https://a.example/', 'alice', 0)], [(1, entity())])
        self.chrome.get_sync_metadata(self.profile, 'Login Data')
        self.assertEqual([], self.chrome.parsed_artifacts)
        self.assertEqual(['Login for https://a.example/, username "alice"'], list(self.metadata_rows().values()))

    def test_a_login_table_without_id_is_not_linked(self):
        self.database(
            'Login Data',
            '''CREATE TABLE logins (origin_url, action_url, username_element, username_value,
                   password_element, password_value BLOB, date_created INTEGER, blacklisted_by_user INTEGER,
                   times_used INTEGER);
               CREATE TABLE sync_entities_metadata (storage_key INTEGER PRIMARY KEY AUTOINCREMENT, metadata VARCHAR);''',
            [('INSERT INTO logins (origin_url, username_value, date_created, blacklisted_by_user, times_used) '
              'VALUES (?, ?, ?, 0, 2)', ('https://a.example/', 'alice', VISIT_US)),
             ('INSERT INTO sync_entities_metadata VALUES (1, ?)', (entity(),))])
        self.chrome.get_sync_metadata(self.profile, 'Login Data')
        self.assertEqual({('Login Data', 'passwords-md-1'): None}, self.metadata_rows())
        self.chrome.get_login_data(self.profile, 'Login Data', [77])
        self.assertEqual(['https://a.example/'], [item.url for item in self.chrome.parsed_artifacts])

    def test_the_same_id_in_the_account_store_is_another_login(self):
        self.make_logins('Login Data', [(1, 'https://local.example/', 'alice', 0)], [(1, entity())])
        self.make_logins('Login Data For Account', [(1, 'https://account.example/', 'bob', 0)], [(1, entity())])
        for name in ('Login Data', 'Login Data For Account'):
            self.chrome.get_sync_metadata(self.profile, name)
        self.assertEqual({
            ('Login Data', 'passwords-md-1'): 'Login for https://local.example/, username "alice"',
            ('Login Data For Account', 'A-passwords-md-1'): 'Login for https://account.example/, username "bob"'},
            self.metadata_rows())

    def test_a_deleted_entity_is_not_linked_to_a_record_with_its_id(self):
        self.make_logins('Login Data', [(1, 'https://a.example/', 'alice', 0)], [(1, entity(deleted=True))])
        self.chrome.get_sync_metadata(self.profile, 'Login Data')
        self.assertEqual([None], list(self.metadata_rows().values()))
        self.assertEqual(['deleted'], list(self.metadata_rows('sync_state').values()))

    def test_typed_urls_and_visits(self):
        self.make_history()
        self.chrome.get_sync_metadata(self.profile, 'History')
        self.assertEqual({
            ('History', 'typed_urls-md-7'): 'URL https://a.example/ "A"',
            ('History', 'typed_urls-md-99'): None,
            # Both visits at that microsecond are named, and the one after it is told apart.
            ('History', f'history-md-{VISIT_US}'): 'Visit to https://a.example/ "A"; Visit to https://b.example/',
            ('History', f'history-md-{VISIT_US + 1}'): 'Visit to https://a.example/ "A"',
            ('History', f'history-md-{VISIT_US + 2}'): None}, self.metadata_rows())

    def test_bookmarks(self):
        self.make_bookmarks()
        self.chrome.get_sync_metadata(self.profile, 'Bookmarks')
        self.assertEqual({
            # A permanent folder has no row of its own, but is named here.
            ('Bookmarks', 'bookmarks-md-1'): 'Bookmark folder "Bookmarks bar"',
            ('Bookmarks', 'bookmarks-md-5'): 'Bookmark folder "Work" in "Bookmarks bar"',
            ('Bookmarks', 'bookmarks-md-6'): 'Bookmark https://wiki.example/ "Wiki"'}, self.metadata_rows())
        self.assertEqual({
            ('Bookmarks', 'bookmarks-md-1'): 'synced',
            ('Bookmarks', 'bookmarks-md-5'): 'synced',
            ('Bookmarks', 'bookmarks-md-6'): 'pending upload'}, self.metadata_rows('sync_state'))

    def test_a_missing_field_is_not_named_none(self):
        self.make_logins('Login Data', [(1, None, 'alice', 0), (2, None, None, 1), (3, None, None, 0),
                                        (4, 'None', 'None', 0)],
                         [(n, entity()) for n in (1, 2, 3, 4)])
        self.make_history()
        con = sqlite3.connect(os.path.join(self.profile, 'History'))
        con.execute('UPDATE urls SET url = NULL')
        con.commit()
        con.close()
        for name in ('Login Data', 'History'):
            self.chrome.get_sync_metadata(self.profile, name)
        self.assertEqual({
            ('Login Data', 'passwords-md-1'): 'Login, username "alice"',
            ('Login Data', 'passwords-md-2'): '"Never save password" entry',
            ('Login Data', 'passwords-md-3'): 'Login, no username',
            # The text None, if that is what is stored, is kept.
            ('Login Data', 'passwords-md-4'): 'Login for None, username "None"',
            ('History', 'typed_urls-md-7'): 'URL "A"',
            ('History', 'typed_urls-md-99'): None,
            # The second visit at this time has neither a URL nor a title.
            ('History', f'history-md-{VISIT_US}'): 'Visit to "A"',
            ('History', f'history-md-{VISIT_US + 1}'): 'Visit to "A"',
            ('History', f'history-md-{VISIT_US + 2}'): None}, self.metadata_rows())

    def test_a_bookmark_with_a_missing_field_is_not_named_none(self):
        roots = {'bookmark_bar': {'id': '1', 'type': 'folder', 'children': [
            {'id': '2', 'type': 'url', 'name': 'Wiki'},
            {'id': '3', 'type': 'url'},
            {'id': '4', 'type': 'folder', 'name': 'None', 'children': []}]}}
        self.assertEqual({'1': 'Bookmark folder, no name', '2': 'Bookmark "Wiki"', '3': 'Bookmark, no URL or name',
                          '4': 'Bookmark folder "None"'},
                         Chrome._bookmark_descriptions(roots, ParseFailures('test')))

    def test_a_malformed_bookmark_tree_does_not_cost_the_metadata(self):
        # Only the nodes that can't be read go unnamed. Every metadata row is kept.
        wiki = {'id': '6', 'type': 'url', 'name': 'Wiki', 'url': 'https://wiki.example/'}
        work = 'Bookmark folder "Work"'
        for roots, named in (
                ({'bookmark_bar': {'id': '5', 'type': 'folder', 'name': 'Work', 'children': 42}, 'other': wiki},
                 {5: work, 6: 'Bookmark https://wiki.example/ "Wiki"'}),
                ({'bookmark_bar': {'id': '5', 'type': 'folder', 'name': 'Work', 'children': {'0': wiki}}}, {5: work}),
                ([wiki], {}),
                ('text', {})):
            with self.subTest(roots=roots):
                self.make_bookmarks()
                path = os.path.join(self.profile, 'Bookmarks')
                with open(path, encoding='utf-8') as f:
                    bookmarks = json.load(f)
                bookmarks['roots'] = roots
                with open(path, 'w', encoding='utf-8') as f:
                    json.dump(bookmarks, f)
                self.chrome.parsed_sync_data.clear()
                result = self.chrome.get_sync_metadata(self.profile, 'Bookmarks')
                self.assertEqual({('Bookmarks', f'bookmarks-md-{node_id}'): named.get(node_id) for node_id in (1, 5, 6)},
                                 self.metadata_rows())
                # The part that couldn't be read is counted, so the empty values are explained.
                self.assertEqual((4, 1), (result.count, result.unparsed_records))


class TestRecordSyncState(_SyncedProfile):

    def test_logins(self):
        self.make_logins('Login Data', [(1, 'https://a.example/', 'alice', 0), (2, 'https://b.example/', 'bob', 0)],
                         [(1, entity(sequence=1, server_version=-1))])
        self.chrome.get_login_data(self.profile, 'Login Data', [130])
        self.chrome.apply_sync_states()
        states = {(item.url, item.sync_state) for item in self.chrome.parsed_artifacts}
        self.assertEqual({('https://a.example/', 'pending upload'), ('https://b.example/', None)}, states)
        # Sync Data wasn't parsed, and reading it for the state doesn't add its rows.
        self.assertEqual([], self.chrome.parsed_sync_data)

    def test_visits(self):
        self.make_history()
        self.chrome.get_history(self.profile, 'History', [86], 'url')
        self.chrome.apply_sync_states()
        states = sorted((item.url, item.visit_time, item.sync_state) for item in self.chrome.parsed_artifacts)
        self.assertEqual([
            # Its own history metadata says it is waiting to go up.
            ('https://a.example/', VISIT, 'pending upload'),
            # Its own metadata says synced.
            ('https://a.example/', VISIT + datetime.timedelta(microseconds=1), 'synced'),
            # Shares the first visit's time, so the same history metadata.
            ('https://b.example/', VISIT, 'pending upload')], states)

    def test_a_visit_falls_back_to_its_typed_url(self):
        self.make_history()
        con = sqlite3.connect(os.path.join(self.profile, 'History'))
        con.execute('DELETE FROM history_sync_metadata')
        con.commit()
        con.close()
        self.chrome.get_history(self.profile, 'History', [86], 'url')
        self.chrome.apply_sync_states()
        self.assertEqual({('https://a.example/', 'synced'), ('https://b.example/', None)},
                         {(item.url, item.sync_state) for item in self.chrome.parsed_artifacts})

    def test_a_visit_has_no_state_if_its_own_metadata_could_not_be_read(self):
        # typed_urls metadata is read first. If the read then fails, a visit may have metadata
        # of its own that was never reached, so its URL's state can't stand in for it.
        self.make_history()
        con = sqlite3.connect(os.path.join(self.profile, 'History'))
        con.execute('DROP TABLE history_sync_metadata')
        con.execute('CREATE TABLE history_sync_metadata (storage_key INTEGER PRIMARY KEY)')
        con.commit()
        con.close()
        self.chrome.get_history(self.profile, 'History', [86], 'url')
        with self.assertLogs('pyhindsight.browsers.chrome', 'WARNING') as logs:
            self.chrome.apply_sync_states()
        self.assertEqual({('https://a.example/', None), ('https://b.example/', None)},
                         {(item.url, item.sync_state) for item in self.chrome.parsed_artifacts})
        self.assertIn('left without a sync state', '\n'.join(logs.output))

    def change_history(self, *statements):
        con = sqlite3.connect(os.path.join(self.profile, 'History'))
        for sql, row in statements:
            con.execute(sql, row)
        con.commit()
        con.close()

    def test_metadata_that_is_a_number_does_not_stop_the_rest(self):
        self.make_history()
        self.change_history(('UPDATE history_sync_metadata SET value = 5 WHERE storage_key = ?', (VISIT_US,)))
        self.chrome.get_history(self.profile, 'History', [86], 'url')
        self.chrome.apply_sync_states()
        self.assertEqual([
            # It has metadata of its own, but what it says can't be told.
            ('https://a.example/', VISIT, 'tracked'),
            ('https://a.example/', VISIT + datetime.timedelta(microseconds=1), 'synced'),
            ('https://b.example/', VISIT, 'tracked')],
            sorted((item.url, item.visit_time, item.sync_state) for item in self.chrome.parsed_artifacts))
        # The stored value is kept in the metadata's own row, and counted.
        result = self.chrome.get_sync_metadata(self.profile, 'History')
        self.assertEqual(1, result.unparsed_records)
        self.assertIn('Raw value: 5', [item.value for item in self.chrome.parsed_sync_data])

    def test_login_metadata_that_is_a_number_does_not_stop_the_rest(self):
        self.make_logins('Login Data', [(1, 'https://a.example/', 'alice', 0), (2, 'https://b.example/', 'bob', 0)], [])
        con = sqlite3.connect(os.path.join(self.profile, 'Login Data'))
        # The real column is VARCHAR, which would turn an inserted number into text.
        con.execute('DROP TABLE sync_entities_metadata')
        con.execute('CREATE TABLE sync_entities_metadata (storage_key INTEGER PRIMARY KEY, metadata BLOB)')
        con.executemany('INSERT INTO sync_entities_metadata VALUES (?, ?)', [(1, 5), (2, entity())])
        con.commit()
        con.close()
        self.chrome.get_login_data(self.profile, 'Login Data', [130])
        self.chrome.apply_sync_states()
        self.assertEqual({('https://a.example/', 'tracked'), ('https://b.example/', 'synced')},
                         {(item.url, item.sync_state) for item in self.chrome.parsed_artifacts})

    def test_an_error_in_one_file_does_not_stop_the_others(self):
        self.make_history()
        self.make_logins('Login Data', [(1, 'https://login.example/', 'alice', 0)], [(1, entity())])
        self.chrome.get_history(self.profile, 'History', [86], 'url')
        self.chrome.get_login_data(self.profile, 'Login Data', [130])
        read = self.chrome._read_sync_metadata

        def fail_on_history(path, file_name):
            if file_name == 'History':
                raise ValueError('invented')
            return read(path, file_name)

        with mock.patch.object(self.chrome, '_read_sync_metadata', fail_on_history), \
                self.assertLogs('pyhindsight.browsers.chrome', 'ERROR') as logs:
            self.chrome.apply_sync_states()
        self.assertEqual({('https://a.example/', None), ('https://b.example/', None), ('https://login.example/', 'synced')},
                         {(item.url, item.sync_state) for item in self.chrome.parsed_artifacts})
        # Read once, so logged once, however many visits there are.
        self.assertEqual(1, len(logs.output))
        self.assertIn('History', logs.output[0])

    def test_a_visit_is_matched_by_its_stored_time(self):
        # A damaged time that gets read as another date still names the visit's own metadata.
        self.make_history()
        self.change_history(
            ('DELETE FROM visits WHERE id > 1', ()),
            ('UPDATE visits SET visit_time = 1700000000', ()),
            ('INSERT INTO history_sync_metadata VALUES (1700000000, ?)', (entity(sequence=1, server_version=-1),)))
        self.chrome.get_history(self.profile, 'History', [86], 'url')
        self.chrome.apply_sync_states()
        self.assertEqual([('https://a.example/', 'pending upload')],
                         [(item.url, item.sync_state) for item in self.chrome.parsed_artifacts])

    def test_a_visit_time_not_stored_as_an_integer_still_matches(self):
        stored = VISIT_US - VISIT_US % 8  # exact as a float
        for value in (stored, float(stored), str(stored), str(stored).encode()):
            with self.subTest(value=value):
                self.make_history()
                self.change_history(
                    ('DROP TABLE visits', ()),
                    # No type on visit_time, so SQLite keeps the value as it is given.
                    ('CREATE TABLE visits (id INTEGER PRIMARY KEY, url, visit_time, from_visit, visit_duration, '
                     'transition)', ()),
                    ('INSERT INTO visits VALUES (1, 7, ?, 0, 0, 1)', (value,)),
                    ('INSERT INTO history_sync_metadata VALUES (?, ?)', (stored, entity(sequence=1, server_version=-1))))
                self.chrome.parsed_artifacts.clear()
                self.chrome.get_history(self.profile, 'History', [86], 'url')
                self.chrome.apply_sync_states()
                self.assertEqual(['pending upload'], [item.sync_state for item in self.chrome.parsed_artifacts])
                os.remove(os.path.join(self.profile, 'History'))

    def test_bookmarks(self):
        self.make_bookmarks()
        self.chrome.get_bookmarks(self.profile, 'Bookmarks', [130])
        self.chrome.apply_sync_states()
        self.assertEqual({('Work', 'synced'), ('Wiki', 'pending upload')},
                         {(item.name, item.sync_state) for item in self.chrome.parsed_artifacts})

    def test_no_sync_metadata_leaves_it_empty(self):
        self.make_logins('Login Data', [(1, 'https://a.example/', 'alice', 0)], [])
        self.chrome.get_login_data(self.profile, 'Login Data', [130])
        self.chrome.apply_sync_states()
        self.assertEqual({None}, {item.sync_state for item in self.chrome.parsed_artifacts})


class TestOutputs(_SyncedProfile):
    """The state and the record named reach XLSX, SQLite and JSONL."""

    def setUp(self):
        super().setUp()
        self.make_logins('Login Data', [(1, 'https://a.example/', 'alice', 0)], [(1, entity())])
        self.chrome.get_login_data(self.profile, 'Login Data', [130])
        self.chrome.get_sync_metadata(self.profile, 'Login Data')
        self.chrome.apply_sync_states()
        self.session = _session(self.chrome)
        self.output = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.output)

    def test_xlsx(self):
        import openpyxl
        path = os.path.join(self.output, 'out.xlsx')
        self.session.generate_excel(path)
        workbook = openpyxl.load_workbook(path)
        sync = workbook['Sync Data']
        headers = [cell.value for cell in sync[2]]
        row = dict(zip(headers, [cell.value for cell in sync[3]]))
        self.assertEqual(('synced', 'Login for https://a.example/, username "alice"'),
                         (row['Sync State'], row['Refers To']))
        timeline = workbook['Timeline']
        headers = [cell.value for cell in timeline[2]]
        states = {row[headers.index('Sync State')].value for row in timeline.iter_rows(min_row=3)}
        self.assertEqual({'synced'}, states)

    def test_sqlite(self):
        path = os.path.join(self.output, 'out.sqlite')
        self.session.generate_sqlite(path)
        con = sqlite3.connect(path)
        self.addCleanup(con.close)
        self.assertEqual(
            [('synced', 'Login for https://a.example/, username "alice"')],
            con.execute("SELECT sync_state, refers_to FROM sync_data WHERE type = 'entity metadata'").fetchall())
        self.assertEqual({('synced',)}, set(con.execute("SELECT sync_state FROM timeline").fetchall()))

    def test_jsonl(self):
        path = os.path.join(self.output, 'out.jsonl')
        self.session.generate_jsonl(path)
        with open(path, encoding='utf-8') as f:
            records = [json.loads(line) for line in f]
        metadata = [r for r in records if r.get('key') == 'passwords-md-1']
        self.assertEqual([('synced', 'Login for https://a.example/, username "alice"')],
                         [(r.get('sync_state'), r.get('refers_to')) for r in metadata])
        logins = [r for r in records if r.get('data_type', '').startswith('chrome:login')]
        self.assertTrue(logins)
        self.assertEqual({'synced'}, {r.get('sync_state') for r in logins})


def _session(chrome):
    from pyhindsight.analysis import AnalysisSession
    session = AnalysisSession.__new__(AnalysisSession)
    session.parsed_artifacts = chrome.parsed_artifacts
    session.parsed_storage = []
    session.parsed_extension_data = []
    session.parsed_sync_data = chrome.parsed_sync_data
    session.preferences = []
    session.installed_extensions = None
    session.plugin_results = {}
    session.artifact_filter = None
    session.timezone = UTC
    return session


if __name__ == '__main__':
    unittest.main()
