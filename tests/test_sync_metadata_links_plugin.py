"""The plugin naming the record each sync metadata row is about (#455)."""
import base64
import datetime
import json
import os
import shutil
import sqlite3
import tempfile
import unittest

from pyhindsight import utils
from pyhindsight.analysis import AnalysisSession
from pyhindsight.browsers.chrome import Chrome
from pyhindsight.lib.proto.components.sync.protocol.bookmark_model_metadata_pb2 import BookmarkModelMetadata
from pyhindsight.lib.proto.components.sync.protocol.entity_metadata_pb2 import EntityMetadata
from pyhindsight.plugins import sync_metadata_links

UTC = datetime.timezone.utc
VISIT = datetime.datetime(2025, 3, 1, 12, 0, 0, 123457, tzinfo=UTC)
VISIT_US = (VISIT - utils.WEBKIT_EPOCH) // datetime.timedelta(microseconds=1)
TAG = ' [Sync Metadata Links]'


def entity(deleted=False):
    return EntityMetadata(client_tag_hash='hash', is_deleted=deleted).SerializeToString()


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
             ('INSERT INTO history_sync_metadata VALUES (?, ?)', (VISIT_US, entity())),
             ('INSERT INTO history_sync_metadata VALUES (?, ?)', (VISIT_US + 1, entity())),
             ('INSERT INTO history_sync_metadata VALUES (?, ?)', (VISIT_US + 2, entity()))])

    def run_plugin(self):
        session = AnalysisSession()
        session.parsed_artifacts = self.chrome.parsed_artifacts
        session.parsed_sync_data = self.chrome.parsed_sync_data
        result = sync_metadata_links.plugin(session)
        return result, {(os.path.basename(i.source_path), i.key): i.interpretation
                        for i in session.parsed_sync_data if i.row_type == 'entity metadata'}


class TestLinks(_SyncedProfile):

    def test_logins(self):
        self.make_logins('Login Data', [(1, 'https://a.example/', 'alice', 0), (2, 'https://b.example/', '', 1),
                                        (3, 'https://c.example/', '', 0)],
                         [(1, entity()), (2, entity()), (3, entity()), (4, entity())])
        self.chrome.get_login_data(self.profile, 'Login Data', [130])
        self.chrome.get_sync_metadata(self.profile, 'Login Data')
        result, rows = self.run_plugin()
        self.assertEqual({
            ('Login Data', 'passwords-md-1'): 'Login for https://a.example/, username "alice"' + TAG,
            ('Login Data', 'passwords-md-2'): '"Never save password" entry for https://b.example/' + TAG,
            ('Login Data', 'passwords-md-3'): 'Login for https://c.example/, no username' + TAG,
            # No record: left empty, not called deleted.
            ('Login Data', 'passwords-md-4'): ''}, rows)
        self.assertEqual('3 sync metadata rows linked', result)

    def _chrome_77_logins(self, id_column):
        self.database(
            'Login Data',
            f'''CREATE TABLE logins ({id_column} origin_url, action_url, username_element, username_value,
                   password_element, password_value BLOB, date_created INTEGER, blacklisted_by_user INTEGER,
                   times_used INTEGER);
               CREATE TABLE sync_entities_metadata (storage_key INTEGER PRIMARY KEY AUTOINCREMENT, metadata VARCHAR);''',
            [('INSERT INTO logins (origin_url, username_value, date_created, blacklisted_by_user, times_used) '
              'VALUES (?, ?, ?, 0, 2)', ('https://a.example/', 'alice', VISIT_US)),
             ('INSERT INTO sync_entities_metadata VALUES (1, ?)', (entity(),))])
        self.chrome.get_login_data(self.profile, 'Login Data', [77])
        self.chrome.get_sync_metadata(self.profile, 'Login Data')
        return self.run_plugin()[1]

    def test_a_login_from_before_date_last_used_is_linked(self):
        self.assertEqual(
            {('Login Data', 'passwords-md-1'): 'Login for https://a.example/, username "alice"' + TAG},
            self._chrome_77_logins('id INTEGER PRIMARY KEY AUTOINCREMENT,'))

    def test_a_login_table_without_id_is_still_parsed(self):
        self.assertEqual({('Login Data', 'passwords-md-1'): ''}, self._chrome_77_logins(''))
        self.assertEqual(['https://a.example/'], [item.url for item in self.chrome.parsed_artifacts])

    def test_the_same_id_in_the_account_store_is_another_login(self):
        self.make_logins('Login Data', [(1, 'https://local.example/', 'alice', 0)], [(1, entity())])
        self.make_logins('Login Data For Account', [(1, 'https://account.example/', 'bob', 0)], [(1, entity())])
        for name in ('Login Data', 'Login Data For Account'):
            self.chrome.get_login_data(self.profile, name, [130])
            self.chrome.get_sync_metadata(self.profile, name)
        _, rows = self.run_plugin()
        self.assertEqual({
            ('Login Data', 'passwords-md-1'): 'Login for https://local.example/, username "alice"' + TAG,
            ('Login Data For Account', 'A-passwords-md-1'): 'Login for https://account.example/, username "bob"' + TAG},
            rows)

    def test_a_deleted_entity_is_not_linked_to_a_record_with_its_id(self):
        self.make_logins('Login Data', [(1, 'https://a.example/', 'alice', 0)], [(1, entity(deleted=True))])
        self.chrome.get_login_data(self.profile, 'Login Data', [130])
        self.chrome.get_sync_metadata(self.profile, 'Login Data')
        self.assertEqual([''], list(self.run_plugin()[1].values()))

    def test_typed_urls_and_visits(self):
        self.make_history()
        self.chrome.get_history(self.profile, 'History', [86], 'url')
        self.chrome.get_sync_metadata(self.profile, 'History')
        _, rows = self.run_plugin()
        self.assertEqual({
            ('History', 'typed_urls-md-7'): 'URL https://a.example/ "A"' + TAG,
            ('History', 'typed_urls-md-99'): '',
            # Both visits at that microsecond are named, and the one after it is told apart.
            ('History', f'history-md-{VISIT_US}'):
                'Visit to https://a.example/ "A"; Visit to https://b.example/' + TAG,
            ('History', f'history-md-{VISIT_US + 1}'): 'Visit to https://a.example/ "A"' + TAG,
            ('History', f'history-md-{VISIT_US + 2}'): ''}, rows)

    def test_bookmarks(self):
        metadata = BookmarkModelMetadata()
        for node_id in (1, 5, 6):
            metadata.bookmarks_metadata.add(id=node_id).metadata.client_tag_hash = 'hash'
        added = str(VISIT_US)
        with open(os.path.join(self.profile, 'Bookmarks'), 'w', encoding='utf-8') as f:
            json.dump({'roots': {'bookmark_bar': {
                'id': '1', 'type': 'folder', 'name': 'Bookmarks bar', 'children': [
                    {'id': '5', 'type': 'folder', 'name': 'Work', 'date_added': added, 'date_modified': added,
                     'children': [{'id': '6', 'type': 'url', 'name': 'Wiki', 'url': 'https://wiki.example/',
                                   'date_added': added}]}]}},
                'sync_metadata': base64.b64encode(metadata.SerializeToString()).decode()}, f)
        self.chrome.get_bookmarks(self.profile, 'Bookmarks', [130])
        self.chrome.get_sync_metadata(self.profile, 'Bookmarks')
        _, rows = self.run_plugin()
        self.assertEqual({
            # The permanent folders have no row of their own.
            ('Bookmarks', 'bookmarks-md-1'): '',
            ('Bookmarks', 'bookmarks-md-5'): 'Bookmark folder "Work" in "Bookmarks bar"' + TAG,
            ('Bookmarks', 'bookmarks-md-6'): 'Bookmark https://wiki.example/ "Wiki"' + TAG}, rows)

    def test_records_of_another_profile_are_not_used(self):
        self.make_logins('Login Data', [(1, 'https://a.example/', 'alice', 0)], [(1, entity())])
        self.chrome.get_login_data(self.profile, 'Login Data', [130])
        self.chrome.get_sync_metadata(self.profile, 'Login Data')
        for item in self.chrome.parsed_artifacts:
            item.profile = 'another profile'
        result, rows = self.run_plugin()
        self.assertEqual(('0 sync metadata rows linked', ['']), (result, list(rows.values())))


if __name__ == '__main__':
    unittest.main()
