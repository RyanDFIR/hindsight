"""Older Firefox profiles lack columns and tables the current queries name. Each
parser reads what the database has rather than losing the whole artifact."""

import datetime
import os
import shutil
import sqlite3
import tempfile
import unittest

from pyhindsight.browsers.firefox import Firefox


def _make_firefox(profile):
    ff = Firefox(profile, no_copy=True, temp_dir=None,
                 timezone=datetime.UTC)
    ff.parsed_artifacts = []
    ff.parsed_storage = []
    return ff


class OlderSchemaTest(unittest.TestCase):
    def setUp(self):
        self.profile = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.profile, ignore_errors=True)

    def make_db(self, directory, name, script, rows=()):
        os.makedirs(directory, exist_ok=True)
        db = sqlite3.connect(os.path.join(directory, name))
        db.executescript(script)
        for sql, params in rows:
            db.execute(sql, params)
        db.commit()
        db.close()


class TestCookiesWithoutSameSite(OlderSchemaTest):
    def test_cookies_are_read_without_the_samesite_column(self):
        self.make_db(self.profile, 'cookies.sqlite',
                     'CREATE TABLE moz_cookies(id INTEGER PRIMARY KEY, name TEXT, '
                     'value TEXT, host TEXT, path TEXT, expiry INTEGER, '
                     'lastAccessed INTEGER, creationTime INTEGER, isSecure INTEGER, '
                     'isHttpOnly INTEGER);',
                     [(("INSERT INTO moz_cookies VALUES (1, 'sid', 'abc', '.example.com', "
                        "'/', 0, 1500000000000000, 1500000000000000, 1, 0)"), ())])
        ff = _make_firefox(self.profile)

        self.assertEqual(1, ff.get_cookies(self.profile, 'cookies.sqlite'))
        cookie = ff.parsed_artifacts[0]
        self.assertEqual('sid', cookie.name)
        self.assertEqual('example.com', cookie.url)


class TestPermissionsFromMozHosts(OlderSchemaTest):
    def test_permissions_fall_back_to_moz_hosts(self):
        self.make_db(self.profile, 'permissions.sqlite',
                     'CREATE TABLE moz_hosts(id INTEGER PRIMARY KEY, host TEXT, '
                     'type TEXT, permission INTEGER, expireType INTEGER, '
                     'expireTime INTEGER, modificationTime INTEGER, appId INTEGER, '
                     'isInBrowserElement INTEGER);',
                     [(("INSERT INTO moz_hosts VALUES (1, 'example.com', 'geo', 1, 0, 0, "
                        "1500000000000, 0, 0)"), ())])
        ff = _make_firefox(self.profile)

        self.assertEqual(1, ff.get_permissions(self.profile, 'permissions.sqlite'))
        perm = ff.parsed_artifacts[0]
        self.assertEqual('example.com', perm.url)
        self.assertEqual('geo', perm.key)
        self.assertEqual('Allow', perm.value)
        self.assertEqual(datetime.datetime(2017, 7, 14, 2, 40, tzinfo=datetime.UTC),
                         perm.timestamp)

    def test_moz_hosts_without_modification_time(self):
        self.make_db(self.profile, 'permissions.sqlite',
                     'CREATE TABLE moz_hosts(id INTEGER PRIMARY KEY, host TEXT, '
                     'type TEXT, permission INTEGER, expireType INTEGER, '
                     'expireTime INTEGER);',
                     [("INSERT INTO moz_hosts VALUES (1, 'example.com', 'popup', 2, 0, 0)",
                       ())])
        ff = _make_firefox(self.profile)

        self.assertEqual(1, ff.get_permissions(self.profile, 'permissions.sqlite'))
        self.assertEqual('Deny', ff.parsed_artifacts[0].value)


class TestCacheApiWithoutBodySize(OlderSchemaTest):
    def test_entries_are_read_without_response_body_disk_size(self):
        cache_dir = os.path.join(self.profile, 'storage', 'default',
                                 'https+++example.com', 'cache')
        self.make_db(cache_dir, 'caches.sqlite',
                     'CREATE TABLE storage(cache_id INT, key BLOB);'
                     'CREATE TABLE entries(id INT, cache_id INT, request_method TEXT, '
                     'request_url_no_query TEXT, request_url_query TEXT, '
                     'request_referrer TEXT, response_status INT, '
                     'response_status_text TEXT, response_body_id TEXT);'
                     'CREATE TABLE response_headers(entry_id INT, name TEXT, value TEXT);',
                     [("INSERT INTO storage VALUES (1, ?)", ('static'.encode('utf-16-le'),)),
                      (("INSERT INTO entries VALUES (1, 1, 'GET', 'https://example.com/a', "
                        "'', '', 200, 'OK', NULL)"), ()),
                      ("INSERT INTO response_headers VALUES (1, 'content-type', 'text/css')",
                       ())])
        ff = _make_firefox(self.profile)

        result = ff.get_cache_storage(self.profile)
        self.assertEqual((1, 0), (result.count, result.unparsed_sources))
        item = ff.parsed_artifacts[0]
        self.assertEqual('https://example.com/a', item.url)
        self.assertEqual('text/css', item.data_summary)


if __name__ == '__main__':
    unittest.main()
