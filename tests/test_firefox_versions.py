"""Firefox version detection, and reading databases that older Firefox versions wrote."""
import contextlib
import datetime
import json
import os
import pathlib
import sqlite3
import tempfile
import unittest

from pyhindsight.analysis import HindsightEncoder
from pyhindsight.browsers import firefox_schema_versions
from pyhindsight.browsers.firefox import Firefox

UTC = datetime.timezone.utc
LOGGER = 'pyhindsight.browsers.firefox'


class ProfileTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.profile = os.path.join(tmp.name, 'profile')
        self.copies = os.path.join(tmp.name, 'copies')
        os.makedirs(self.profile)
        os.makedirs(self.copies)

    def make_db(self, name, user_version, script='CREATE TABLE t(id);', rows=(), folder=''):
        directory = os.path.join(self.profile, folder)
        os.makedirs(directory, exist_ok=True)
        with contextlib.closing(sqlite3.connect(os.path.join(directory, name))) as db:
            db.executescript(script)
            for sql, values in rows:
                db.execute(sql, values)
            db.execute(f'PRAGMA user_version = {user_version}')
            db.commit()

    def make_schemas(self, places=None, cookies=None, permissions=None):
        for name, user_version in (('places', places), ('cookies', cookies), ('permissions', permissions)):
            if user_version is not None:
                self.make_db(f'{name}.sqlite', user_version)

    def write_last_version(self, version):
        with open(os.path.join(self.profile, 'compatibility.ini'), 'w', encoding='utf-8') as f:
            f.write(f'[Compatibility]\nLastVersion={version}_20210204182252/20210204182252\nLastOSABI=WINNT_x86_64\n')

    def firefox(self, browser_name='Firefox'):
        return Firefox(self.profile, browser_name=browser_name, temp_dir=self.copies, timezone=UTC)

    def detected(self, browser_name='Firefox'):
        firefox = self.firefox(browser_name)
        firefox.determine_version(self.profile)
        return firefox


class TestDetermineVersion(ProfileTest):

    def test_the_databases_narrow_each_other(self):
        # places 53 is Firefox 69-80, cookies 11 is 74-78.
        self.make_schemas(places=53, cookies=11, permissions=11)
        firefox = self.detected()
        self.assertEqual([74, 75, 76, 77, 78], firefox.version)
        self.assertEqual('Firefox v74-78', firefox.browser_and_version())

    def test_compatibility_ini_names_the_version(self):
        self.make_schemas(places=53, cookies=11, permissions=11)
        self.write_last_version('76.0.1')
        firefox = self.detected()
        self.assertEqual([76], firefox.version)
        self.assertEqual('Firefox v76', firefox.browser_and_version())

    def test_schema_changes_made_after_the_tag_a_version_was_read_at(self):
        # Firefox 14 and 23 were released with the schema of the version after them.
        for version, places, cookies, permissions in ((14, 21, 4, 2), (23, 23, 5, 3)):
            with self.subTest(version=version):
                self.setUp()
                self.make_schemas(places=places, cookies=cookies, permissions=permissions)
                self.write_last_version(f'{version}.0.1')
                self.assertEqual([version], self.detected().version)

    def test_compatibility_ini_alone_is_enough(self):
        self.write_last_version('12.0')
        self.assertEqual([12], self.detected().version)

    def test_a_damaged_compatibility_ini_is_ignored(self):
        self.make_schemas(places=53, cookies=11, permissions=11)
        self.write_last_version('7' * 5000 + '.0')
        self.assertEqual([74, 75, 76, 77, 78], self.detected().version)

    def test_a_version_the_databases_contradict_is_not_used(self):
        # Waterfox numbers its own releases; 6.0 is built on Firefox 115.
        self.make_schemas(places=74, cookies=12, permissions=12)
        self.write_last_version('6.0.18')
        with self.assertLogs(LOGGER, level='WARNING') as logs:
            firefox = self.detected()
        self.assertEqual([115, 116, 117], firefox.version)
        self.assertIn('says version 6', '\n'.join(logs.output))

    def test_a_firefox_newer_than_the_data_is_still_named(self):
        newest = max(firefox_schema_versions.SCHEMA_VERSIONS)
        schemas = firefox_schema_versions.SCHEMA_VERSIONS[newest]
        self.make_schemas(places=schemas['places.sqlite'] + 1, cookies=schemas['cookies.sqlite'],
                          permissions=schemas['permissions.sqlite'])
        self.write_last_version(f'{newest + 5}.0')
        self.assertEqual([newest + 5], self.detected().version)

    def test_a_database_that_disagrees_is_ignored(self):
        # cookies 5 is Firefox 18-43: a file copied in from an older profile.
        self.make_schemas(places=75, cookies=5)
        with self.assertLogs(LOGGER, level='WARNING') as logs:
            firefox = self.detected()
        self.assertEqual((118, 124), (firefox.version[0], firefox.version[-1]))
        self.assertIn('cookies.sqlite does not match', '\n'.join(logs.output))

    def test_older_than_the_data_shows_the_schema_version(self):
        self.make_schemas(places=10)
        firefox = self.detected()
        self.assertEqual([], firefox.version)
        self.assertEqual('Firefox, places schema v10', firefox.browser_and_version())

    def test_tor_is_not_given_a_firefox_version_as_its_own(self):
        self.make_schemas(places=43, cookies=9)
        self.write_last_version('60.5.1')
        tor = self.detected('Tor')
        self.assertEqual([60], tor.version)
        self.assertEqual('Tor, based on Firefox 60', tor.browser_and_version())

    def test_an_empty_profile(self):
        firefox = self.detected()
        self.assertEqual([], firefox.version)
        self.assertEqual('Firefox, version unknown', firefox.browser_and_version())

    def test_schemas_seen_in_real_profiles(self):
        # The version in compatibility.ini, and the schema versions beside it.
        for version, places, cookies, permissions in [
            (24, 23, 5, 3), (42, 30, 5, 8), (52, 35, 7, 9), (57, 39, 8, 9), (59, 41, 9, 9), (60, 43, 9, None),
            (76, 53, 11, 11), (82, 54, 12, 11), (85, 54, 12, 11), (87, 54, 12, 11), (94, 59, 12, 11),
            (101, 66, 12, 12), (123, 75, 12, 12),
        ]:
            with self.subTest(version=version):
                row = firefox_schema_versions.SCHEMA_VERSIONS[version]
                self.assertEqual((places, cookies), (row['places.sqlite'], row['cookies.sqlite']))
                if permissions is not None:
                    self.assertEqual(permissions, row['permissions.sqlite'])


class TestCookies(ProfileTest):
    EXPIRY = datetime.datetime(2026, 12, 1, 8, 30, tzinfo=UTC)

    def cookie(self, user_version, expiry, same_site=True):
        column, value = (', sameSite INTEGER', ', 0') if same_site else ('', '')
        self.make_db(
            'cookies.sqlite', user_version,
            'CREATE TABLE moz_cookies(id INTEGER PRIMARY KEY, name TEXT, value TEXT, host TEXT, path TEXT, '
            f'expiry INTEGER, lastAccessed INTEGER, creationTime INTEGER, isSecure INTEGER, isHttpOnly INTEGER{column});',
            [(f"INSERT INTO moz_cookies VALUES (1, 'sid', 'abc', '.example.com', '/', ?, "
              f"1700000000000000, 1700000000000000, 1, 1{value})", (expiry,))])
        firefox = self.detected()
        self.assertEqual(1, firefox.get_cookies(self.profile, 'cookies.sqlite'))
        return firefox.parsed_artifacts[0]

    def test_expiry_is_seconds_up_to_schema_15(self):
        self.assertEqual(self.EXPIRY, self.cookie(15, int(self.EXPIRY.timestamp())).expires_utc)

    def test_expiry_is_milliseconds_from_schema_16(self):
        self.assertEqual(self.EXPIRY, self.cookie(16, int(self.EXPIRY.timestamp()) * 1000).expires_utc)

    def test_a_millisecond_expiry_early_in_unix_time(self):
        # 86400000 ms is 1970-01-02; as seconds it would be 1972.
        self.assertEqual(datetime.datetime(1970, 1, 2, tzinfo=UTC), self.cookie(17, 86_400_000).expires_utc)

    def test_a_millisecond_expiry_past_year_9999_is_left_empty(self):
        self.assertIsNone(self.cookie(17, 2 ** 62).expires_utc)

    def test_cookies_are_read_without_the_samesite_column(self):
        self.assertEqual('sid', self.cookie(8, int(self.EXPIRY.timestamp()), same_site=False).name)

    def test_a_missing_column_falls_back_when_the_version_says_it_should_be_there(self):
        self.assertEqual('sid', self.cookie(12, int(self.EXPIRY.timestamp()), same_site=False).name)


class TestPermissions(ProfileTest):
    COLUMNS = 'id INTEGER PRIMARY KEY, host TEXT, type TEXT, permission INTEGER, expireType INTEGER, expireTime INTEGER'

    def permission(self, user_version, columns, values):
        self.make_db('permissions.sqlite', user_version, f'CREATE TABLE moz_hosts({columns});',
                     [(f'INSERT INTO moz_hosts VALUES ({", ".join("?" * len(values))})', values)])
        firefox = self.detected()
        self.assertEqual(1, firefox.get_permissions(self.profile, 'permissions.sqlite'))
        return firefox.parsed_artifacts[0]

    def test_moz_hosts(self):
        item = self.permission(4, self.COLUMNS + ', modificationTime INTEGER',
                               (1, 'example.com', 'geo', 1, 0, 0, 1_500_000_000_000))
        self.assertEqual(('example.com', 'geo', 'Allow'), (item.url, item.key, item.value))
        self.assertEqual(datetime.datetime(2017, 7, 14, 2, 40, tzinfo=UTC), item.timestamp)

    def test_moz_hosts_before_it_recorded_a_time(self):
        item = self.permission(3, self.COLUMNS, (1, 'example.com', 'popup', 2, 0, 0))
        self.assertEqual('Deny', item.value)
        self.assertIsNone(item.timestamp)
        # JSONL puts a datetime on every record, so the label has to say it isn't one.
        self.assertEqual('Not a time', json.loads(json.dumps(item, cls=HindsightEncoder))['timestamp_desc'])

    def test_a_null_time_is_not_the_epoch(self):
        item = self.permission(4, self.COLUMNS + ', modificationTime INTEGER',
                               (1, 'example.com', 'geo', 1, 0, 0, None))
        self.assertIsNone(item.timestamp)

    def test_a_database_newer_than_the_detected_version(self):
        # places 30 is Firefox 41-47, permissions 12 is 96-149.
        self.make_schemas(places=30, cookies=5)
        self.write_last_version('41.0')
        self.make_db('permissions.sqlite', 12,
                     'CREATE TABLE moz_perms(id INTEGER PRIMARY KEY, origin TEXT, type TEXT, '
                     'permission INTEGER, expireType INTEGER, expireTime INTEGER, modificationTime INTEGER);',
                     [("INSERT INTO moz_perms VALUES (1, 'https://example.com', 'geo', 1, 0, 0, ?)",
                       (1_700_000_000_000,))])
        firefox = self.detected()
        self.assertEqual([41], firefox.version)
        self.assertEqual(1, firefox.get_permissions(self.profile, 'permissions.sqlite'))

    def test_no_known_table_is_a_failure(self):
        self.make_db('permissions.sqlite', 12)
        with self.assertLogs(LOGGER, level='ERROR'):
            self.assertIsNone(self.detected().get_permissions(self.profile, 'permissions.sqlite'))


class TestCacheApi(ProfileTest):
    BODY_ID = '{11111111-2222-3333-4444-5555555555a0}'

    def make_origin(self, origin, entries, size_column):
        self.make_db(
            'caches.sqlite', 29 if size_column else 25,
            'CREATE TABLE storage(cache_id INT, key BLOB);'
            'CREATE TABLE entries(id INT, cache_id INT, request_method TEXT, request_url_no_query TEXT, '
            'request_url_query TEXT, request_referrer TEXT, response_status INT, response_status_text TEXT, '
            f'response_body_id TEXT{", response_body_disk_size INT" if size_column else ""});'
            'CREATE TABLE response_headers(entry_id INT, name TEXT, value TEXT);',
            [(f"INSERT INTO entries VALUES (?, 1, 'GET', ?, '', '', 200, 'OK', ?{', ?' if size_column else ''})", entry)
             for entry in entries],
            folder=os.path.join('storage', 'default', origin, 'cache'))

    def test_origins_at_different_schemas_in_one_profile(self):
        self.write_last_version('123.0')
        self.make_origin('https+++new.example', [(1, 'https://new.example/a', self.BODY_ID, 10)], True)
        self.make_origin('https+++old.example', [(1, 'https://old.example/a', self.BODY_ID)], False)
        firefox = self.detected()
        result = firefox.get_cache_storage(self.profile)
        self.assertEqual((2, 0), (result.count, result.unparsed_sources))
        self.assertEqual({'https://new.example/a': '10 bytes', 'https://old.example/a': ''},
                         {item.url: item.data_summary for item in firefox.parsed_artifacts})

    def test_the_size_is_read_whatever_version_was_detected(self):
        # places 75 and cookies 12 are Firefox 118-123; the size column came in 122. Waterfox
        # writes its own version number.
        for schemas, last_version in (({'places': 75, 'cookies': 12}, None), ({}, '6.5.1')):
            with self.subTest(schemas=schemas, last_version=last_version):
                self.setUp()
                self.make_schemas(**schemas)
                if last_version:
                    self.write_last_version(last_version)
                self.make_origin('https+++a.example', [(1, 'https://a.example/a', self.BODY_ID, 10)], True)
                firefox = self.detected()
                firefox.get_cache_storage(self.profile)
                self.assertEqual(['10 bytes'], [item.data_summary for item in firefox.parsed_artifacts])

    def test_a_body_of_unknown_size_is_not_called_no_body(self):
        self.make_origin('https+++a.example', [
            (1, 'https://a.example/unknown', self.BODY_ID, None), (2, 'https://a.example/none', None, None)], True)
        firefox = self.detected()
        firefox.get_cache_storage(self.profile)
        self.assertEqual(['', '<no body>'], [item.data_summary for item in firefox.parsed_artifacts])


class TestSchemaData(unittest.TestCase):
    """What the queries assume about the generated data."""

    def first_version_with(self, database, schema_version):
        return min(version for version, row in firefox_schema_versions.SCHEMA_VERSIONS.items()
                   if row[database] >= schema_version)

    def test_the_versions_the_queries_are_keyed_by(self):
        self.assertEqual(56, self.first_version_with('places.sqlite', 38))
        self.assertEqual(58, self.first_version_with('cookies.sqlite', 9))
        self.assertEqual(142, self.first_version_with('cookies.sqlite', 16))
        self.assertEqual(35, self.first_version_with('permissions.sqlite', 4))
        self.assertEqual(42, self.first_version_with('permissions.sqlite', 5))

    def test_every_version_has_every_database(self):
        versions = sorted(firefox_schema_versions.SCHEMA_VERSIONS)
        self.assertEqual(list(range(13, versions[-1] + 1)), versions)
        for version, row in firefox_schema_versions.SCHEMA_VERSIONS.items():
            self.assertEqual(set(firefox_schema_versions.SOURCE_PATHS), set(row), version)


class TestUpdateTool(unittest.TestCase):
    """The offline parts of tools/update_firefox_schema_versions.py."""

    @classmethod
    def setUpClass(cls):
        import importlib.util
        path = pathlib.Path(__file__).resolve().parent.parent / 'tools' / 'update_firefox_schema_versions.py'
        spec = importlib.util.spec_from_file_location('update_firefox_schema_versions', path)
        cls.tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.tool)

    def test_the_best_tag_for_each_version(self):
        tags = ['FIREFOX_AURORA_13_BASE', 'FIREFOX_BETA_29_END', 'FIREFOX_BETA_29_BASE', 'FIREFOX_AURORA_29_BASE',
                'FIREFOX_125_0_1_RELEASE', 'FIREFOX_125_0_3_RELEASE', 'FIREFOX_125_0b9_RELEASE',
                'FIREFOX_115_0_2_RELEASE', 'FIREFOX_115_47_0esr_RELEASE', 'FIREFOX_115_0_2_BUILD1',
                'FIREFOX_163_0b9_RELEASE', 'FIREFOX_163_0b10_RELEASE', 'FIREFOX_4_0b12_RELEASE', 'FIREFOX_RELEASE_9']
        self.assertEqual({
            13: 'FIREFOX_AURORA_13_BASE', 29: 'FIREFOX_BETA_29_END', 115: 'FIREFOX_115_0_2_RELEASE',
            125: 'FIREFOX_125_0_3_RELEASE', 163: 'FIREFOX_163_0b10_RELEASE'}, self.tool.pick_release_tags(tags))

    def test_the_forms_firefox_has_used(self):
        for source, expected in [
            ('#define DATABASE_SCHEMA_VERSION 54', 54),
            ('const unsigned long DATABASE_SCHEMA_VERSION = 75;', 75),
            ('constexpr auto COOKIES_SCHEMA_VERSION = 17;\nSetSchemaVersion(COOKIES_SCHEMA_VERSION);', 17),
            ('#define HOSTS_SCHEMA_VERSION 9  // was HOSTS_SCHEMA_VERSION 8', 9),
            ('int x = 1;', None),
        ]:
            with self.subTest(source=source):
                self.assertEqual(expected, self.tool.schema_version_in(source))


if __name__ == '__main__':
    unittest.main()
