import datetime
import os
import sqlite3
import tempfile
import unittest

from pyhindsight.browsers.firefox import Firefox


FIXTURE_DIR = os.path.join('tests', 'fixtures', 'firefox')


def _make_firefox():
    ff = Firefox(FIXTURE_DIR, no_copy=True, temp_dir=None,
                 timezone=datetime.timezone.utc)
    ff.parsed_artifacts = []
    ff.parsed_storage = []
    ff.preferences = []
    return ff


class TestFirefoxPermissions(unittest.TestCase):
    def test_count_and_friendly_labels(self):
        ff = _make_firefox()
        reported = ff.get_permissions(FIXTURE_DIR, 'permissions.sqlite')

        self.assertEqual(reported, 2)

        rows = {(a.url, a.key): a for a in ff.parsed_artifacts}
        wiki = rows[('https://en.wikipedia.org', 'desktop-notification')]
        self.assertEqual(wiki.value, 'Deny')
        self.assertIn('Never', wiki.interpretation)

        geo = rows[('https://example.com', 'geo')]
        self.assertEqual(geo.value, 'Allow')
        self.assertIn('At a specific time', geo.interpretation)

    def test_permissions_legacy_moz_hosts_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, 'permissions.sqlite')
            conn = sqlite3.connect(db_path)
            conn.execute(
                'CREATE TABLE moz_hosts ('
                'id INTEGER PRIMARY KEY, host TEXT, type TEXT, '
                'permission INTEGER, expireType INTEGER, expireTime INTEGER)')
            conn.execute(
                "INSERT INTO moz_hosts VALUES (1, 'example.org', 'cookie', 1, 0, 0)")
            conn.execute(
                "INSERT INTO moz_hosts VALUES (2, 'news.example.com', 'popup', 2, 1, 0)")
            conn.commit()
            conn.close()

            ff = Firefox(tmp, no_copy=True, temp_dir=None,
                         timezone=datetime.timezone.utc)
            ff.parsed_artifacts = []
            ff.parsed_storage = []
            ff.preferences = []

            reported = ff.get_permissions(tmp, 'permissions.sqlite')

        self.assertEqual(reported, 2)
        rows = {(a.url, a.key): a for a in ff.parsed_artifacts}
        cookie_perm = rows[('example.org', 'cookie')]
        self.assertEqual(cookie_perm.value, 'Allow')
        self.assertEqual(cookie_perm.interpretation, 'Never')
        self.assertEqual(
            cookie_perm.timestamp,
            datetime.datetime.fromtimestamp(0, datetime.timezone.utc))

        popup_perm = rows[('news.example.com', 'popup')]
        self.assertEqual(popup_perm.value, 'Deny')
        self.assertEqual(popup_perm.interpretation, 'At session end')

    def test_permissions_moz_perms_without_modification_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, 'permissions.sqlite')
            conn = sqlite3.connect(db_path)
            conn.execute(
                'CREATE TABLE moz_perms ('
                'id INTEGER PRIMARY KEY, origin TEXT, type TEXT, '
                'permission INTEGER, expireType INTEGER, expireTime INTEGER)')
            conn.execute(
                "INSERT INTO moz_perms VALUES "
                "(1, 'https://example.org', 'geo', 1, 0, 0)")
            conn.commit()
            conn.close()

            ff = Firefox(tmp, no_copy=True, temp_dir=None,
                         timezone=datetime.timezone.utc)
            ff.parsed_artifacts = []
            ff.parsed_storage = []
            ff.preferences = []

            reported = ff.get_permissions(tmp, 'permissions.sqlite')

        self.assertEqual(reported, 1)
        item = ff.parsed_artifacts[0]
        self.assertEqual(item.url, 'https://example.org')
        self.assertEqual(item.key, 'geo')
        self.assertEqual(item.value, 'Allow')
        self.assertEqual(
            item.timestamp,
            datetime.datetime.fromtimestamp(0, datetime.timezone.utc))


class TestFirefoxPrefs(unittest.TestCase):
    def test_prefs_count(self):
        ff = _make_firefox()
        reported = ff.get_preferences(FIXTURE_DIR, 'prefs.js')
        # Fixture has 10 user_pref lines; the parser also emits curated rows.
        self.assertGreaterEqual(reported, 10)

    def test_homepage_and_download_dir_surface(self):
        ff = _make_firefox()
        reported = ff.get_preferences(FIXTURE_DIR, 'prefs.js')

        pref_rows = ff.preferences[0]['data']
        by_name = {p['name']: p['value'] for p in pref_rows if p.get('name')}
        self.assertEqual(by_name.get('browser.startup.homepage'),
                         'https://en.wikipedia.org/')
        self.assertEqual(by_name.get('browser.download.lastDir'),
                         'C:\\Users\\test\\Downloads')
        self.assertFalse(by_name.get('toolkit.telemetry.enabled'))
        self.assertTrue(by_name.get('signon.rememberSignons'))


class TestFirefoxLogins(unittest.TestCase):
    def test_login_emits_three_timestamp_rows(self):
        ff = _make_firefox()
        reported = ff.get_logins(FIXTURE_DIR, 'logins.json')

        # One credential, three distinct timestamps -> three rows.
        self.assertEqual(reported, 3)

        row_types = sorted(a.row_type for a in ff.parsed_artifacts)
        self.assertEqual(row_types, [
            'login (created)',
            'login (last used)',
            'login (password changed)',
        ])
        for a in ff.parsed_artifacts:
            self.assertEqual(a.url, 'https://en.wikipedia.org')
            self.assertEqual(a.value, '<encrypted>')


class TestFirefoxExtensions(unittest.TestCase):
    def test_one_extension_with_signed_state_label(self):
        ff = _make_firefox()
        reported = ff.get_extensions(FIXTURE_DIR, 'extensions.json')

        self.assertEqual(reported, 1)
        ext = ff.installed_extensions['data'][0]
        self.assertEqual(ext.ext_id, 'uBlock0@raymondhill.net')
        self.assertEqual(ext.name, 'uBlock Origin')
        self.assertEqual(ext.version, '1.55.0')
        self.assertIn('"signedState": "Signed"', ext.manifest)

    def test_fills_the_fields_the_extensions_worksheet_shows(self):
        ff = _make_firefox()
        ff.get_extensions(FIXTURE_DIR, 'extensions.json')

        # No 'presentation', or the generic promotion would give it a sheet of its own.
        self.assertEqual(['data'], list(ff.installed_extensions))
        ext = ff.installed_extensions['data'][0]
        self.assertEqual(datetime.datetime(2024, 1, 15, 12, 0, tzinfo=datetime.timezone.utc),
                         ext.install_time)
        self.assertEqual(datetime.datetime(2024, 1, 22, 12, 0, tzinfo=datetime.timezone.utc),
                         ext.update_time)
        self.assertEqual('app-profile', ext.location)
        self.assertEqual('Enabled', ext.state)
        self.assertEqual('Signed', ext.signed_state)
        self.assertEqual('extensions.json', ext.source)


if __name__ == '__main__':
    unittest.main()
