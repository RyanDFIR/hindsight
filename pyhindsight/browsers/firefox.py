# -*- coding: utf-8 -*-
import copy
import datetime
import functools
import json
import logging
import operator
import os
import re
import sqlite3
import struct
import urllib.parse

from pyhindsight import utils
from pyhindsight.browsers import firefox_schema_versions
from pyhindsight.browsers.webbrowser import (
    ParseFailures, WebBrowser, timeline_sort_key, versions_for_schema)

log = logging.getLogger(__name__)


# moz_historyvisits.visit_type values from PlacesUtils:
# https://searchfox.org/mozilla-central/source/toolkit/components/places/nsINavHistoryService.idl
FIREFOX_VISIT_TYPES = {
    1: 'Link',
    2: 'Typed',
    3: 'Bookmark',
    4: 'Embed',
    5: 'Redirect (permanent)',
    6: 'Redirect (temporary)',
    7: 'Download',
    8: 'Framed Link',
    9: 'Reload',
}

# The cookies.sqlite schema version from which moz_cookies.expiry is in milliseconds
# rather than seconds (CookiePersistentStorage.cpp, the upgrade from 15).
COOKIE_EXPIRY_MS_SCHEMA_VERSION = 16

# moz_bookmarks.type values
BOOKMARK_TYPE_URL = 1
BOOKMARK_TYPE_FOLDER = 2
BOOKMARK_TYPE_SEPARATOR = 3

# cache2 entry layout (see CacheFileMetadata.h in mozilla-central). Body is
# divided into 256 KiB chunks with a uint16 hash per chunk written between
# the body and the metadata block; the file ends with a uint32 offset to the
# start of the metadata block.
CACHE2_CHUNK_SIZE = 256 * 1024
CACHE2_HASH_SIZE = 2
CACHE2_MIN_ENTRY_SIZE = 41  # 4 hash + 32 header + 1 key + null + 4 offset

# Firefox cache keys look like `O^partitionKey=%28...%29,:https://www.example.com/...`;
# the URL is the trailing scheme://... segment.
_CACHE2_URL_RE = re.compile(rb'(https?://[^\x00]+)$')

# Matches `user_pref("key", value);` lines in prefs.js.
_PREFS_LINE_RE = re.compile(
    r'^user_pref\(\s*"([^"]+)"\s*,\s*(.*?)\s*\)\s*;\s*$'
)

# Forensically interesting Firefox preferences, grouped for the XLSX sheet.
INTERESTING_PREFS = [
    ('Identity & Account', [
        ('services.sync.username', 'Firefox Account email (logged-in user)'),
        ('services.sync.lastSync', 'Last Firefox Sync time (unix seconds)'),
        ('services.sync.numClients', 'Number of devices linked to this account'),
        ('identity.fxaccounts.lastSignedInUserHash', 'Hashed identity of last FxA user'),
    ]),
    ('Startup & Homepage', [
        ('browser.startup.homepage', 'Configured homepage URL(s)'),
        ('browser.startup.page', 'What to show on startup (1=homepage, 3=last session)'),
        ('browser.newtabpage.enabled', 'New tab page enabled'),
        ('browser.startup.lastColdStartupCheck', 'Last cold-start check (unix seconds)'),
        ('app.installation.timestamp', 'Firefox installation timestamp (PRTime)'),
    ]),
    ('Downloads', [
        ('browser.download.lastDir', 'Last directory used to save a download'),
        ('browser.download.dir', 'Configured default download directory'),
        ('browser.download.folderList',
         'Default download folder type (0=Desktop, 1=Downloads, 2=custom)'),
        ('browser.download.useDownloadDir', 'Skip the Save As prompt'),
        ('browser.download.alwaysOpenPanel', 'Always open the downloads panel'),
    ]),
    ('Network & Proxy', [
        ('network.proxy.type',
         'Proxy mode (0=none, 1=manual, 2=PAC, 4=auto-detect, 5=system)'),
        ('network.proxy.http', 'Manual HTTP proxy host'),
        ('network.proxy.http_port', 'Manual HTTP proxy port'),
        ('network.proxy.ssl', 'Manual HTTPS proxy host'),
        ('network.proxy.socks', 'Manual SOCKS proxy host'),
        ('network.proxy.no_proxies_on', 'Domains bypassing the proxy'),
        ('network.proxy.autoconfig_url', 'PAC file URL'),
        ('network.trr.mode', 'DNS-over-HTTPS mode'),
        ('network.trr.uri', 'DNS-over-HTTPS resolver URL'),
    ]),
    ('Privacy & Tracking Protection', [
        ('privacy.donottrackheader.enabled', 'Send Do-Not-Track header'),
        ('privacy.globalprivacycontrol.enabled', 'Send Global Privacy Control'),
        ('privacy.trackingprotection.enabled', 'Enhanced Tracking Protection'),
        ('privacy.history.custom', 'Using custom history settings'),
        ('privacy.sanitize.sanitizeOnShutdown', 'Clear history on shutdown'),
        ('privacy.clearOnShutdown.history', 'Clear browsing history on shutdown'),
        ('privacy.clearOnShutdown.cookies', 'Clear cookies on shutdown'),
        ('privacy.clearOnShutdown.downloads', 'Clear download list on shutdown'),
        ('privacy.clearOnShutdown.formdata', 'Clear form data on shutdown'),
    ]),
    ('Search & Region', [
        ('browser.search.region', 'Country code used to pick default engines'),
        ('browser.search.suggest.enabled', 'Show search suggestions'),
        ('browser.urlbar.placeholderName', 'Active default search engine name'),
        ('browser.search.defaultenginename', 'Configured default search engine'),
        ('browser.search.lastModifiedTopic', 'Last search-config modification (PRTime)'),
        ('intl.accept_languages', 'Languages sent in HTTP Accept-Language'),
    ]),
    ('Passwords & Autofill', [
        ('signon.rememberSignons', 'Save logins and passwords for websites'),
        ('signon.management.page.breach-alerts.enabled', 'Show login breach alerts'),
        ('signon.autofillForms', 'Autofill saved usernames/passwords'),
        ('browser.formfill.enable', 'Save form entries'),
        ('extensions.formautofill.addresses.enabled', 'Save and fill addresses'),
        ('extensions.formautofill.creditCards.enabled', 'Save and fill credit cards'),
    ]),
    ('Telemetry & Updates', [
        ('app.update.auto', 'Apply updates automatically'),
        ('app.update.background.lastInstalledTaskVersion', 'Last background-update task version'),
        ('toolkit.telemetry.enabled', 'Send telemetry to Mozilla'),
        ('datareporting.healthreport.uploadEnabled', 'Send Health Report data'),
        ('toolkit.telemetry.lastUpdate', 'Last telemetry upload (unix seconds)'),
    ]),
    ('Containers & Profiles', [
        ('privacy.userContext.enabled', 'Container tabs enabled'),
        ('extensions.installedFromFXA', 'Add-ons installed via FxA'),
        ('browser.engagement.profileCount', 'Number of profiles on this install'),
    ]),
]

# Where Firefox keeps a cache that lives outside the profile directory, as
# (profile fragment, cache fragment) written with forward slashes.
#   Windows: %APPDATA%\Mozilla\Firefox -> %LOCALAPPDATA%\Mozilla\Firefox
#   macOS:   ~/Library/Application Support/Firefox -> ~/Library/Caches/Firefox
_CACHE_REDIRECTS = (
    ('/roaming/mozilla/firefox/', '/Local/Mozilla/Firefox/'),
    ('/library/application support/firefox/', '/Library/Caches/Firefox/'),
)


def redirected_cache_paths(profile_path):
    """Yield the out-of-profile cache locations implied by `profile_path`.

    Pure string work: it says where to look, not whether anything is there. These
    describe where the *evidence* keeps its cache, so they must not depend on the OS
    Hindsight is running on. Windows profiles get parsed on Linux and the reverse.

    Searched in a forward-slashed copy because one path can mix separators (the input
    is however the user typed it, everything discovered below it is joined with
    os.sep). Replacing backslashes is one character for one, so offsets map straight
    back onto the original, and the separator already at the match keeps the rebuilt
    path in the style the rest of it uses.
    """
    probe = profile_path.replace('\\', '/').lower()
    for needle, replacement in _CACHE_REDIRECTS:
        start = probe.find(needle)
        if start < 0:
            continue
        separator = profile_path[start]
        yield (profile_path[:start]
               + replacement.replace('/', separator)
               + profile_path[start + len(needle):])


class Firefox(WebBrowser):
    def __init__(self, profile_path, browser_name=None, cache_path=None, version=None, timezone=None,
                 no_copy=None, temp_dir=None, artifact_filter=None):
        WebBrowser.__init__(
            self, profile_path, browser_name=browser_name, cache_path=cache_path, version=version,
            timezone=timezone, no_copy=no_copy, temp_dir=temp_dir, artifact_filter=artifact_filter)
        # Honor a variant passed by the caller (e.g. "Tor"); Tor Browser is
        # Firefox-based and currently shares this parser, differing only in variant.
        self.browser_name = browser_name or "Firefox"
        self.timezone = timezone
        self.no_copy = no_copy
        self.temp_dir = temp_dir

        if self.version is None:
            self.version = []
        if self.structure is None:
            self.structure = {}

    def _open(self, path, database):
        """Open a profile database, returning None if it could not be opened.

        Callers translate None into their own ``return None``, which the driver records
        as a failed parse for whichever artifact the caller was invoked for. The helper
        deliberately doesn't report anything itself: it has no idea which artifact its
        caller is parsing.
        """
        return utils.open_sqlite_db(self, path, database) or None

    def _stage_file(self, file_path):
        """Copy a non-SQLite profile or cache file into temp_dir unless no_copy is set."""
        return utils.stage_file(self, file_path)

    @staticmethod
    def _visit_type_friendly(visit_type):
        if visit_type is None:
            return None
        return FIREFOX_VISIT_TYPES.get(visit_type, f'Unknown ({visit_type})')

    @staticmethod
    def _user_version(cursor):
        """A database's schema version, which Firefox keeps in PRAGMA user_version."""
        cursor.execute('PRAGMA user_version')
        row = cursor.fetchone()
        return list(row.values())[0] if row else None

    def _last_version(self, path):
        """The Firefox major version that last ran the profile, per compatibility.ini, or None.

        Firefox rewrites the file at startup whenever its version has changed:
        LastVersion=85.0.1_20210204182252/20210204182252.
        """
        try:
            found = utils.outside_link(os.path.join(path, 'compatibility.ini'), self.evidence_roots)
            if found:
                log.warning(f' - {utils.describe_outside_link(*found)}')
                return None
            with open(os.path.join(path, 'compatibility.ini'), encoding='utf-8', errors='replace') as f:
                # At most four digits: int() raises on thousands of them, and a damaged file
                # shouldn't stop the run.
                match = re.search(r'^LastVersion=(\d{1,4})\.(\S*)', f.read(), re.MULTILINE)
        except FileNotFoundError:
            return None
        except OSError as e:
            log.warning(f' - Could not read compatibility.ini: {e}')
            return None
        if not match:
            return None
        log.info(f' - compatibility.ini: last opened by version {match[1]}.{match[2]}')
        return int(match[1])

    def determine_version(self, path):
        """Work out which Firefox version last opened the profile.

        Like Chrome's, this narrows the possible versions with the schema version each
        database records (see firefox_schema_versions). compatibility.ini then names the
        version exactly. It is checked against the databases rather than taken alone,
        since a browser built on Firefox can write its own version number there (Waterfox
        6), and the version decides which columns the queries ask for.
        """
        known_versions = sorted(firefox_schema_versions.RELEASE_TAGS)
        possible_versions = known_versions[:]
        placed = False
        for database in firefox_schema_versions.SOURCE_PATHS:
            if not os.path.isfile(os.path.join(path, database)):
                continue
            conn = self._open(path, database)
            if not conn:
                continue
            try:
                schema_version = self._user_version(conn.cursor())
            except Exception as e:
                log.warning(f' - Could not read the schema version of {database}: {e}')
                continue
            finally:
                conn.close()
            if not schema_version:
                continue
            self.schema_versions[database] = schema_version
            firefox_versions = versions_for_schema(
                database, schema_version, firefox_schema_versions.SCHEMA_VERSIONS, 'Firefox')
            if firefox_versions is None:
                log.info(f' - {database} schema version {schema_version}: older than Firefox {known_versions[0]}')
                continue
            log.info(f' - {database} schema version {schema_version}: Firefox '
                     f'{firefox_versions[0]}-{firefox_versions[-1]}')
            narrowed = [v for v in possible_versions if v in firefox_versions]
            if not narrowed:
                log.warning(f' - {database} does not match the Firefox versions the other databases do; '
                            'ignoring it for version detection.')
                continue
            possible_versions = narrowed
            placed = True

        last_version = self._last_version(path)
        if last_version is not None:
            newer_than_data = last_version > known_versions[-1] and possible_versions[-1] == known_versions[-1]
            if not placed or last_version in possible_versions or newer_than_data:
                possible_versions = [last_version]
                placed = True
            else:
                log.warning(f' - compatibility.ini says version {last_version}, but the databases were written by '
                            f'Firefox {possible_versions[0]}-{possible_versions[-1]}; using the databases.')

        if not placed:
            # Nothing names a Firefox version; say what is known instead.
            if 'places.sqlite' in self.schema_versions:
                self.version_is_browser_version = False
                self.display_version = f'places schema v{self.schema_versions["places.sqlite"]}'
            return

        self.version = possible_versions
        low, high = possible_versions[0], possible_versions[-1]
        self.display_version = low if low == high else f'{low}-{high}'
        if self.browser_name == 'Tor':
            # Tor Browser has its own version numbers, so "Tor 60" would name a release
            # that doesn't exist.
            self.version_is_browser_version = False
            self.display_version = f'based on Firefox {self.display_version}'

    def _execute_versioned_query(self, cursor, queries, artifact_name, version=None):
        """Execute the right query from a {oldest Firefox version it works on: sql} dict.

        Starts with the query for the newest Firefox version the profile could be from, or
        'version' if given. A query that is too new fails and the next older one is tried,
        but one that is too old works and silently leaves out the newer columns. If no
        older query works either, the database is newer than the detected version, so the
        newer queries are tried too. Raises the last error if none of them work.
        """
        if version is None:
            version = self.version[-1] if self.version else max(queries)
        candidates = (sorted((v for v in queries if v <= version), reverse=True)
                      + sorted(v for v in queries if v > version))
        for candidate in candidates:
            try:
                cursor.execute(queries[candidate])
                log.info(f' - Using {artifact_name} query for Firefox v{candidate}')
                return
            except sqlite3.OperationalError as e:
                if candidate == candidates[-1]:
                    raise
                log.warning(f' - {artifact_name} query for Firefox v{candidate} '
                            f'failed ({e}); trying another')

    def get_history(self, path, database='places.sqlite', row_type='url'):
        results = []
        log.info(f'History items from {database}:')

        conn = self._open(path, database)
        if not conn:
            return None

        # Queries for different versions. `hidden` rows are framed/redirect-only entries
        # the user didn't navigate to; they are kept so examiners can filter in the output
        # rather than us deciding.
        queries = {
            # places schema 38 added description and preview_image_url.
            56: (
                "SELECT p.id AS place_id, p.url, p.title, p.visit_count, "
                "       p.typed, p.hidden, p.last_visit_date, p.frecency, "
                "       p.description, p.preview_image_url, "
                "       v.id AS visit_id, v.visit_date, v.visit_type, "
                "       v.from_visit, v.session, "
                "       (SELECT url FROM moz_places "
                "         WHERE id = (SELECT place_id FROM moz_historyvisits "
                "                      WHERE id = v.from_visit)) AS from_url "
                "FROM moz_places p "
                "JOIN moz_historyvisits v ON p.id = v.place_id"
            ),
            1: (
                "SELECT p.id AS place_id, p.url, p.title, p.visit_count, "
                "       p.typed, p.hidden, p.last_visit_date, p.frecency, "
                "       v.id AS visit_id, v.visit_date, v.visit_type, "
                "       v.from_visit, v.session, "
                "       (SELECT url FROM moz_places "
                "         WHERE id = (SELECT place_id FROM moz_historyvisits "
                "                      WHERE id = v.from_visit)) AS from_url "
                "FROM moz_places p "
                "JOIN moz_historyvisits v ON p.id = v.place_id"
            ),
        }

        try:
            cursor = conn.cursor()
            try:
                self._execute_versioned_query(cursor, queries, 'history')
            except sqlite3.OperationalError as e:
                log.error(f' - Could not query history with any known schema: {e}')
                return None

            source_item = utils.relpath(os.path.join(path, database), self.profile_path)
            for row in cursor:
                visit_time = utils.to_datetime(row.get('visit_date'), self.timezone, unit='unix_us')
                last_visit_time = utils.to_datetime(row.get('last_visit_date'), self.timezone, unit='unix_us') \
                    if row.get('last_visit_date') else visit_time

                new_row = Firefox.URLItem(
                    profile=self.profile_path,
                    visit_id=row.get('visit_id'),
                    url=row.get('url'),
                    title=row.get('title'),
                    visit_time=visit_time,
                    last_visit_time=last_visit_time,
                    visit_count=row.get('visit_count'),
                    typed_count=row.get('typed'),  # 0/1 flag in Firefox, not a count
                    from_visit=row.get('from_visit'),
                    transition=row.get('visit_type'),
                    hidden=row.get('hidden'),
                    favicon_id=None,
                )
                new_row.row_type = row_type
                new_row.transition_friendly = Firefox._visit_type_friendly(row.get('visit_type'))
                new_row.source_item = source_item
                from_url = row.get('from_url')
                if from_url:
                    new_row.interpretation = f'Referrer: {from_url}'
                results.append(new_row)

            self.parsed_artifacts.extend(results)
            return len(results)
        finally:
            conn.close()

    def get_bookmarks(self, path, database='places.sqlite'):
        # moz_bookmarks stores folders and bookmarks in the same table; split by `type`.
        results = []
        log.info(f'Bookmark items from {database}:')

        conn = self._open(path, database)
        if not conn:
            return None

        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT b.id, b.type, b.fk, b.parent, b.title, b.dateAdded, "
                "       b.lastModified, b.guid, p.url "
                "FROM moz_bookmarks b "
                "LEFT JOIN moz_places p ON b.fk = p.id"
            )
            rows = cursor.fetchall()
            folder_titles = {r['id']: (r['title'] or '') for r in rows if r['type'] == BOOKMARK_TYPE_FOLDER}

            source_item = utils.relpath(os.path.join(path, database), self.profile_path)
            for row in rows:
                bm_type = row.get('type')
                parent_folder = folder_titles.get(row.get('parent'), '')
                date_added = utils.to_datetime(row.get('dateAdded'), self.timezone, unit='unix_us')
                date_modified = utils.to_datetime(row.get('lastModified'), self.timezone, unit='unix_us') \
                    if row.get('lastModified') else date_added

                if bm_type == BOOKMARK_TYPE_URL:
                    item = Firefox.BookmarkItem(
                        profile=self.profile_path,
                        date_added=date_added,
                        name=row.get('title') or '',
                        url=row.get('url'),
                        parent_folder=parent_folder,
                    )
                    item.source_item = source_item
                    results.append(item)
                elif bm_type == BOOKMARK_TYPE_FOLDER:
                    # Skip the synthetic top-level roots (menu/toolbar/tags/unfiled/mobile).
                    if row.get('parent') in (None, 0):
                        continue
                    item = Firefox.BookmarkFolderItem(
                        profile=self.profile_path,
                        date_added=date_added,
                        date_modified=date_modified,
                        name=row.get('title') or '',
                        parent_folder=parent_folder,
                    )
                    item.source_item = source_item
                    results.append(item)

            self.parsed_artifacts.extend(results)
            return len(results)
        finally:
            conn.close()

    def get_cookies(self, path, database='cookies.sqlite'):
        # Firefox cookies are unencrypted at rest. Emit separate (created)
        # and (accessed) rows like the Chrome parser does.
        results = []
        log.info(f'Cookie items from {database}:')

        conn = self._open(path, database)
        if not conn:
            return None

        # Queries for different versions
        queries = {
            # cookies schema 9 added sameSite.
            58: ("SELECT name, value, host, path, expiry, lastAccessed, creationTime, "
                 "       isSecure, isHttpOnly, sameSite "
                 "FROM moz_cookies"),
            1: ("SELECT name, value, host, path, expiry, lastAccessed, creationTime, "
                "       isSecure, isHttpOnly "
                "FROM moz_cookies"),
        }

        try:
            cursor = conn.cursor()
            try:
                # Firefox 142 (cookies schema 16) multiplied every stored expiry by 1000.
                # The columns are the same before and after, so only the database's own
                # schema version says which unit it holds.
                expiry_in_ms = (self._user_version(cursor) or 0) >= COOKIE_EXPIRY_MS_SCHEMA_VERSION
                self._execute_versioned_query(cursor, queries, 'cookies')
            except Exception as e:
                log.error(f' - Could not query cookies: {e}')
                return None

            source_item = utils.relpath(os.path.join(path, database), self.profile_path)
            zero_ts = datetime.datetime.fromtimestamp(0, datetime.timezone.utc)
            for row in cursor:
                creation = utils.to_datetime(row.get('creationTime'), self.timezone, unit='unix_us')
                accessed = utils.to_datetime(row.get('lastAccessed'), self.timezone, unit='unix_us')
                # `expiry` is unix seconds or milliseconds (not PRTime). 0 means session
                # cookie. Add to the epoch rather than use fromtimestamp, which raises
                # OSError on Windows past about year 3000; cookies set to never expire
                # often use 9999-12-31.
                expiry_raw = row.get('expiry')
                if expiry_raw and expiry_in_ms:
                    expires = utils.to_datetime(
                        expiry_raw, self.timezone, unit='unix_ms', none_on_failure=True)
                elif expiry_raw:
                    try:
                        expires = utils.UNIX_EPOCH + datetime.timedelta(seconds=int(expiry_raw))
                        if self.timezone:
                            expires = expires.astimezone(self.timezone)
                    except (OverflowError, OSError, ValueError):
                        expires = None
                else:
                    expires = None

                base = Firefox.CookieItem(
                    profile=self.profile_path,
                    host_key=row.get('host'),
                    path=row.get('path'),
                    name=row.get('name'),
                    value=row.get('value'),
                    creation_utc=creation,
                    last_access_utc=accessed,
                    secure=bool(row.get('isSecure')),
                    http_only=bool(row.get('isHttpOnly')),
                    persistent=bool(expiry_raw),
                    has_expires=bool(expiry_raw),
                    expires_utc=expires,
                )
                host = row.get('host') or ''
                base.url = host.lstrip('.')
                base.source_item = source_item

                created = copy.copy(base)
                created.row_type = 'cookie (created)'
                created.timestamp = creation
                results.append(created)

                if accessed and accessed not in (creation, zero_ts):
                    accessed_row = copy.copy(base)
                    accessed_row.row_type = 'cookie (accessed)'
                    accessed_row.timestamp = accessed
                    results.append(accessed_row)

            self.parsed_artifacts.extend(results)
            return len(results)
        finally:
            conn.close()

    def get_downloads(self, path, database='places.sqlite'):
        # Firefox 24+ stores downloads as moz_annos rows (`downloads/destinationFileURI`)
        # rather than the legacy downloads.sqlite.
        results = []
        log.info(f'Download items from {database}:')

        conn = self._open(path, database)
        if not conn:
            return None

        try:
            cursor = conn.cursor()
            try:
                cursor.execute(
                    "SELECT p.url, a.content AS target, a.dateAdded AS start_time, "
                    "       a.lastModified AS end_time, p.id AS place_id "
                    "FROM moz_places p "
                    "JOIN moz_annos a ON p.id = a.place_id "
                    "JOIN moz_anno_attributes aa ON a.anno_attribute_id = aa.id "
                    "WHERE aa.name = 'downloads/destinationFileURI'"
                )
            except Exception as e:
                log.error(f' - Could not query downloads: {e}')
                return None

            source_item = utils.relpath(os.path.join(path, database), self.profile_path)
            for row in cursor:
                start = utils.to_datetime(row.get('start_time'), self.timezone, unit='unix_us')
                end = utils.to_datetime(row.get('end_time'), self.timezone, unit='unix_us') if row.get('end_time') else start
                target = row.get('target') or ''
                if target.startswith('file:///'):
                    try:
                        target = urllib.parse.unquote(target[len('file:///'):])
                    except Exception:
                        pass

                item = Firefox.DownloadItem(
                    profile=self.profile_path,
                    download_id=row.get('place_id'),
                    url=row.get('url'),
                    received_bytes=None,
                    total_bytes=None,
                    state=None,
                    full_path=target,
                    start_time=start,
                    end_time=end,
                    target_path=target,
                    current_path=target,
                )
                item.row_type = 'download'
                item.timestamp = start
                item.value = target or 'Error retrieving download location'
                item.status_friendly = ''
                item.interrupt_reason_friendly = ''
                item.danger_type_friendly = ''
                item.state_friendly = ''
                item.source_item = source_item
                results.append(item)

            self.parsed_artifacts.extend(results)
            return len(results)
        finally:
            conn.close()

    def get_form_history(self, path, database='formhistory.sqlite'):
        # moz_formhistory rows are values typed into named form fields.
        # Firefox 64+ also tracks timesUsed/firstUsed/lastUsed.
        results = []
        log.info(f'Form history items from {database}:')

        conn = self._open(path, database)
        if not conn:
            return None

        try:
            cursor = conn.cursor()
            has_usage = False
            try:
                cursor.execute("PRAGMA table_info(moz_formhistory)")
                cols = {r['name'] for r in cursor.fetchall()}
                has_usage = {'timesUsed', 'firstUsed', 'lastUsed'}.issubset(cols)
            except Exception:
                pass

            try:
                if has_usage:
                    cursor.execute(
                        "SELECT fieldname, value, timesUsed, firstUsed, lastUsed "
                        "FROM moz_formhistory"
                    )
                else:
                    cursor.execute("SELECT fieldname, value FROM moz_formhistory")
            except Exception as e:
                log.error(f' - Could not query form history: {e}')
                return None

            source_item = utils.relpath(os.path.join(path, database), self.profile_path)
            for row in cursor:
                # 'it'/'ts' are internal timestamp-ish fields excluded by the autopsy parser.
                field = (row.get('fieldname') or '').strip()
                if field.lower() in ('it', 'ts'):
                    continue

                if has_usage:
                    first_used = utils.to_datetime(row.get('firstUsed'), self.timezone, unit='unix_us')
                    item = Firefox.AutofillItem(
                        profile=self.profile_path,
                        date_created=first_used,
                        name=field,
                        value=row.get('value'),
                        count=row.get('timesUsed'),
                    )
                    item.timestamp = first_used
                else:
                    item = Firefox.AutofillItem(
                        profile=self.profile_path,
                        date_created=None,
                        name=field,
                        value=row.get('value'),
                        count=None,
                    )
                    item.timestamp = datetime.datetime.fromtimestamp(0, datetime.timezone.utc)
                item.row_type = 'autofill'
                item.source_item = source_item
                results.append(item)

            self.parsed_artifacts.extend(results)
            return len(results)
        finally:
            conn.close()

    # moz_perms.permission integer; sourced from nsIPermissionManager.idl.
    _PERMISSION_VALUES = {
        0: 'Unknown',
        1: 'Allow',
        2: 'Deny',
        3: 'Prompt',
        8: 'Allow for session',
    }

    _EXPIRE_TYPES = {
        0: 'Never',
        1: 'At session end',
        2: 'At a specific time',
        3: 'Policy-controlled',
    }

    def get_permissions(self, path, database='permissions.sqlite'):
        # moz_perms timestamps are unix milliseconds (not PRTime).
        results = []
        log.info(f'Permissions items from {database}:')

        conn = self._open(path, database)
        if not conn:
            return None

        # Queries for different versions
        queries = {
            # moz_perms, keyed by origin, replaced moz_hosts, keyed by host.
            42: ("SELECT origin, type, permission, expireType, expireTime, "
                 "       modificationTime "
                 "FROM moz_perms"),
            # permissions schema 4 added modificationTime.
            35: ("SELECT host AS origin, type, permission, expireType, expireTime, "
                 "       modificationTime "
                 "FROM moz_hosts"),
            1: ("SELECT host AS origin, type, permission, expireType, expireTime "
                "FROM moz_hosts"),
        }

        try:
            cursor = conn.cursor()
            try:
                self._execute_versioned_query(cursor, queries, 'permissions')
            except Exception as e:
                log.error(f' - Could not query permissions: {e}')
                return None

            source_item = utils.relpath(os.path.join(path, database), self.profile_path)
            for row in cursor:
                mod_ms = row.get('modificationTime')
                if mod_ms is None:
                    # No time was recorded, which is not the same as a recorded 0.
                    mod_time = None
                else:
                    mod_time = utils.to_datetime(mod_ms, self.timezone, unit='unix_ms') if mod_ms else \
                        datetime.datetime.fromtimestamp(0, datetime.timezone.utc)

                perm_value = row.get('permission')
                perm_label = self._PERMISSION_VALUES.get(perm_value, f'Unknown ({perm_value})')
                expire_type = row.get('expireType')
                expire_label = self._EXPIRE_TYPES.get(expire_type, f'Unknown ({expire_type})')

                exp_ms = row.get('expireTime') or 0
                if expire_type == 2 and exp_ms:
                    expires = utils.to_datetime(exp_ms, self.timezone, unit='unix_ms')
                    interpretation = f'{expire_label}: {expires.isoformat()}'
                else:
                    interpretation = expire_label

                item = Firefox.SiteSetting(
                    profile=self.profile_path,
                    url=row.get('origin'),
                    timestamp=mod_time,
                    key=row.get('type'),
                    value=perm_label,
                    interpretation=interpretation,
                )
                item.row_type = 'site setting'
                item.source_item = source_item
                item.name = row.get('type')
                item.value = perm_label
                results.append(item)

            self.parsed_artifacts.extend(results)
            return len(results)
        finally:
            conn.close()

    # SiteSecurityServiceState.bin record layout, from process_slot in Firefox's
    # security/manager/ssl/data_storage/src/lib.rs. A 286-byte slot, all big-endian:
    # checksum[0:2], score[2:4], last accessed[4:6] (days since 1970), key[6:262] (null
    # padded: the host, then ^ and the origin attributes if it has any), value[262:286] as
    # `<expiry_ms>,<state>,<include subdomains>`, and in some versions a fourth, unused
    # number. An expiry of 0 is never. In a slot in use the 16-bit words XOR to 0, and
    # neither the score nor the day is 0.
    _HSTS_RECORD_SIZE = 286
    _HSTS_KEY_OFFSET = 6
    _HSTS_KEY_MAX = 256
    _HSTS_VALUE_OFFSET = 262
    # SecurityPropertyState in nsSiteSecurityService.h. A knockout turns off a host that is
    # on Firefox's built-in (preloaded) HSTS list.
    _HSTS_STATE_KNOCKOUT = 2
    # As strict as ParseHSTSState in nsSiteSecurityService.cpp.
    _HSTS_VALUE_RE = re.compile(rb'(\d+),([012]),([01])(?:,\d+)?')

    def get_hsts(self, path, filename='SiteSecurityServiceState.bin'):
        results = []
        full_path = os.path.join(path, filename)
        log.info(f'HSTS items from {filename}:')
        if not os.path.isfile(full_path):
            log.info(f' - {full_path} not present')
            return 0

        try:
            with open(self._stage_file(full_path), 'rb') as fh:
                blob = fh.read()
        except OSError as e:
            log.error(f' - Could not read {full_path}: {e}')
            return None

        source_item = utils.relpath(full_path, self.profile_path)
        n_records = len(blob) // self._HSTS_RECORD_SIZE
        damaged = 0
        unparsed = ParseFailures('HSTS')
        for i in range(n_records):
            rec = blob[i * self._HSTS_RECORD_SIZE:(i + 1) * self._HSTS_RECORD_SIZE]

            words = struct.unpack('>143H', rec)
            score, last_accessed_day = words[1:3]
            if functools.reduce(operator.xor, words) or not score or not last_accessed_day:
                # Unused, or damaged. Firefox skips these too.
                damaged += any(words)
                continue

            key_bytes = rec[self._HSTS_KEY_OFFSET:self._HSTS_KEY_OFFSET + self._HSTS_KEY_MAX]
            key_bytes = key_bytes.split(b'\x00', 1)[0]
            # Keys carried over from the older .txt file can end in the type of the entry.
            key = key_bytes.decode('utf-8', 'backslashreplace').removesuffix(':HSTS')
            hostname, _, origin_attributes = key.partition('^')

            value_bytes = rec[self._HSTS_VALUE_OFFSET:].rstrip(b'\x00')
            m = self._HSTS_VALUE_RE.fullmatch(value_bytes)
            if not m:
                unparsed.record(f'{filename} record {i} ({hostname})', f'value {value_bytes!r} is not one Firefox would accept')
                continue
            expiry_ms = int(m.group(1))
            state = int(m.group(2))
            include_subdomains = int(m.group(3))

            # state 0 = unset/deleted; skip.
            if state == 0:
                continue

            try:
                # Epoch plus a timedelta, not fromtimestamp: the same on every OS, where
                # fromtimestamp raises OSError on Windows past about year 3000.
                expiry_dt = utils.with_precision(
                    utils.UNIX_EPOCH + datetime.timedelta(milliseconds=expiry_ms), 'ms')
                if self.timezone:
                    expiry_dt = expiry_dt.astimezone(self.timezone)
                expiry_str = expiry_dt.isoformat()
            except (OSError, OverflowError, ValueError):
                expiry_str = str(expiry_ms)

            interpretation_parts = [f'expires {expiry_str}' if expiry_ms else 'never expires']
            if include_subdomains:
                interpretation_parts.append('includeSubdomains=true')
            else:
                interpretation_parts.append('includeSubdomains=false')
            if state == self._HSTS_STATE_KNOCKOUT:
                value = 'Not enforced'
                interpretation_parts.append("state=2 (overrides Firefox's built-in HSTS list)")
            else:
                value = 'Enforced'
                interpretation_parts.append(f'state={state}')
            last_accessed = datetime.date(1970, 1, 1) + datetime.timedelta(days=last_accessed_day)
            interpretation_parts.append(f'last accessed on {last_accessed} (UTC day)')
            if origin_attributes:
                interpretation_parts.append(f'originAttributes=^{urllib.parse.unquote(origin_attributes)}')

            # No creation ts in HSTS records; use file mtime as a soft observed-at.
            try:
                observed = datetime.datetime.fromtimestamp(
                    os.path.getmtime(full_path), datetime.timezone.utc)
                if self.timezone:
                    observed = observed.astimezone(self.timezone)
            except OSError:
                observed = datetime.datetime.fromtimestamp(0, datetime.timezone.utc)

            item = Firefox.SiteSetting(
                profile=self.profile_path,
                url=hostname,
                timestamp=observed,
                key='HSTS',
                value=value,
                interpretation='; '.join(interpretation_parts),
            )
            item.row_type = 'site setting (HSTS)'
            item.name = 'HSTS'
            item.value = value
            item.source_item = source_item
            results.append(item)

        unparsed.record_batch(filename, f'{damaged} damaged records were skipped', damaged)
        if len(blob) % self._HSTS_RECORD_SIZE:
            unparsed.record(filename, 'the last record is cut short')
        self.parsed_artifacts.extend(results)
        return unparsed.result(len(results))

    @staticmethod
    def _parse_prefs_value(raw):
        if raw == 'true':
            return True
        if raw == 'false':
            return False
        if raw == 'null':
            return None
        try:
            return json.loads(raw)
        except (ValueError, json.JSONDecodeError):
            if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
                return raw[1:-1].replace('\\\\', '\\').replace('\\"', '"')
            return raw

    def get_preferences(self, path, prefs_file='prefs.js'):
        full_path = os.path.join(path, prefs_file)
        log.info(f'Preferences from {prefs_file}:')
        if not os.path.isfile(full_path):
            log.info(f' - {full_path} not present')
            return 0

        all_prefs = {}
        try:
            with open(self._stage_file(full_path), 'r', encoding='utf-8', errors='replace') as fh:
                for line in fh:
                    line = line.strip()
                    if not line or line.startswith('//'):
                        continue
                    m = _PREFS_LINE_RE.match(line)
                    if not m:
                        continue
                    name = m.group(1)
                    value = self._parse_prefs_value(m.group(2))
                    all_prefs[name] = value
        except OSError as e:
            log.error(f' - Could not read {full_path}: {e}')
            return None

        results = []
        seen = set()

        for group_name, entries in INTERESTING_PREFS:
            results.append({'group': group_name, 'name': None, 'value': None, 'description': None})
            for key, description in entries:
                if key in all_prefs:
                    value = all_prefs[key]
                    seen.add(key)
                else:
                    value = '<not set>'
                results.append({
                    'group': None,
                    'name': key,
                    'value': value if not isinstance(value, (dict, list)) else json.dumps(value),
                    'description': description,
                })

        # Long tail: every other set pref, grouped by dotted prefix.
        remaining = sorted(k for k in all_prefs if k not in seen)
        if remaining:
            results.append({'group': 'All Other Preferences', 'name': None, 'value': None, 'description': None})
            current_prefix = None
            for key in remaining:
                prefix = key.split('.', 1)[0]
                if prefix != current_prefix:
                    results.append({
                        'group': f'{prefix}.*', 'name': None, 'value': None, 'description': None,
                    })
                    current_prefix = prefix
                value = all_prefs[key]
                results.append({
                    'group': None,
                    'name': key,
                    'value': value if not isinstance(value, (dict, list)) else json.dumps(value),
                    'description': None,
                })

        pref_count = sum(1 for r in results if r['name'] is not None)

        profile_folder = os.path.basename(path.rstrip(os.sep)) or 'profile'
        presentation = {
            'title': f'Preferences ({profile_folder})',
            'columns': [
                {'display_name': 'Group', 'data_name': 'group', 'display_width': 24},
                {'display_name': 'Setting Name', 'data_name': 'name', 'display_width': 50},
                {'display_name': 'Value', 'data_name': 'value', 'display_width': 50},
                {'display_name': 'Description', 'data_name': 'description', 'display_width': 60},
            ],
        }
        # 'browser' is the engine family, which the JSONL preference records are named by.
        self.preferences.append({'data': results, 'presentation': presentation, 'browser': 'Firefox'})
        log.info(f' - Parsed {pref_count} preferences')
        return pref_count

    def get_logins(self, path, filename='logins.json'):
        # Username and password values are NSS/3DES-CBC encrypted (key wrapped in key4.db).
        # We do NOT decrypt; we surface unencrypted metadata + three timestamp rows per login.
        results = []
        full_path = os.path.join(path, filename)
        log.info(f'Saved logins from {filename}:')
        if not os.path.isfile(full_path):
            log.info(f' - {full_path} not present')
            return 0

        try:
            with open(self._stage_file(full_path), 'r', encoding='utf-8', errors='replace') as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError) as e:
            log.error(f' - Could not read {full_path}: {e}')
            return None

        source_item = utils.relpath(full_path, self.profile_path)
        zero_ts = datetime.datetime.fromtimestamp(0, datetime.timezone.utc)

        for login in data.get('logins', []):
            hostname = login.get('hostname') or login.get('formSubmitURL') or ''
            form_url = login.get('formSubmitURL') or ''
            http_realm = login.get('httpRealm') or ''
            user_field = login.get('usernameField') or ''
            pass_field = login.get('passwordField') or ''
            guid = login.get('guid') or ''
            times_used = login.get('timesUsed', 0)
            ever_synced = login.get('everSynced')

            created_ms = login.get('timeCreated') or 0
            last_used_ms = login.get('timeLastUsed') or 0
            pw_changed_ms = login.get('timePasswordChanged') or 0

            def _to_dt(ms):
                if not ms:
                    return zero_ts
                return utils.to_datetime(ms, self.timezone, unit='unix_ms')

            interp_parts = [
                f'GUID: {guid}',
                f'usernameField: {user_field!r}',
                f'passwordField: {pass_field!r}',
                f'timesUsed: {times_used}',
            ]
            if form_url and form_url != hostname:
                interp_parts.append(f'formSubmitURL: {form_url}')
            if http_realm:
                interp_parts.append(f'httpRealm: {http_realm}')
            if ever_synced is not None:
                interp_parts.append(f'everSynced: {ever_synced}')
            interpretation = '; '.join(interp_parts)

            for ts_ms, row_label, ts_name in [
                (created_ms, 'login (created)', 'timeCreated'),
                (last_used_ms, 'login (last used)', 'timeLastUsed'),
                (pw_changed_ms, 'login (password changed)', 'timePasswordChanged'),
            ]:
                if not ts_ms:
                    continue
                # Drop the duplicate row when the timestamp matches creation.
                if row_label.endswith('changed)') and ts_ms == created_ms:
                    continue
                if row_label.endswith('last used)') and ts_ms == created_ms:
                    continue

                item = Firefox.LoginItem(
                    profile=self.profile_path,
                    date_created=_to_dt(ts_ms),
                    url=hostname,
                    name=user_field or '(username field)',
                    value='<encrypted>',
                    count=times_used,
                    interpretation=f'{ts_name}; {interpretation}',
                )
                item.row_type = row_label
                item.timestamp = _to_dt(ts_ms)
                item.source_item = source_item
                results.append(item)

        for guid in data.get('potentiallyVulnerablePasswords', []) or []:
            item = Firefox.LoginItem(
                profile=self.profile_path,
                date_created=zero_ts,
                url='<aggregate>',
                name='potentiallyVulnerablePassword',
                value=guid if isinstance(guid, str) else json.dumps(guid),
                count=None,
                interpretation='Firefox flagged this saved login GUID as potentially exposed in a known breach',
            )
            item.row_type = 'login (vulnerable)'
            item.timestamp = zero_ts
            item.source_item = source_item
            results.append(item)

        self.parsed_artifacts.extend(results)
        return len(results)

    @staticmethod
    def _snappy_decompress(src):
        # Snappy "raw" block: varint(decompressed_len) + tag-prefixed literal/copy records.
        # Pure-Python so we don't take a C-extension dep on python-snappy.
        n = len(src)
        i = 0
        decompressed_len = 0
        shift = 0
        while i < n:
            b = src[i]
            i += 1
            decompressed_len |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
            if shift >= 32:
                raise ValueError('snappy: decompressed length varint too long')

        out = bytearray()
        while i < n and len(out) < decompressed_len:
            tag = src[i]
            i += 1
            tag_type = tag & 0x03
            if tag_type == 0:
                # Literal; top 6 bits = length-1 when < 60, else 60..63 = N-59 extra length bytes.
                length = (tag >> 2) + 1
                if length > 60:
                    extra = length - 60
                    length = 0
                    for j in range(extra):
                        length |= src[i + j] << (8 * j)
                    length += 1
                    i += extra
                out += src[i:i + length]
                i += length
            elif tag_type == 1:
                length = ((tag >> 2) & 0x07) + 4
                offset = ((tag & 0xE0) << 3) | src[i]
                i += 1
                for _ in range(length):
                    out.append(out[-offset])
            elif tag_type == 2:
                length = (tag >> 2) + 1
                offset = src[i] | (src[i + 1] << 8)
                i += 2
                for _ in range(length):
                    out.append(out[-offset])
            else:
                length = (tag >> 2) + 1
                offset = (src[i] | (src[i + 1] << 8) |
                          (src[i + 2] << 16) | (src[i + 3] << 24))
                i += 4
                for _ in range(length):
                    out.append(out[-offset])

        return bytes(out)

    # 8-byte magic for Mozilla's mozLz40 wrapper: magic + uint32 LE decompressed size + LZ4 block.
    _MOZLZ4_MAGIC = b'mozLz40\x00'
    # The declared size is a uint32 the file supplies, so up to 4 GiB. Session and
    # bookmark files are JSON and far smaller than this.
    _MOZLZ4_MAX_SIZE = 256 * 1024 * 1024

    @staticmethod
    def _lz4_block_decompress(src, dest_size):
        # LZ4 block format: token byte (hi=literal_len, lo=match_len), optional 0xff
        # overflow chains for both lengths, literal bytes, 2-byte LE match offset.
        #
        # dest_size is the decoded size the file declares, and the output is never
        # allowed past it. A match can stand for 255 bytes of output per byte of input,
        # so without that check a file's content decides how much memory this takes.
        out = bytearray()
        i = 0
        n = len(src)
        while i < n:
            token = src[i]
            i += 1
            literal_len = token >> 4
            if literal_len == 15:
                while i < n:
                    b = src[i]
                    i += 1
                    literal_len += b
                    if b != 0xFF:
                        break
            if len(out) + literal_len > dest_size:
                raise ValueError('lz4: block decodes to more than its declared size')
            out.extend(src[i:i + literal_len])
            i += literal_len
            if i >= n:
                break
            if i + 2 > n:
                break
            offset = src[i] | (src[i + 1] << 8)
            i += 2
            if offset == 0:
                break
            match_len = (token & 0x0F) + 4
            if (token & 0x0F) == 15:
                while i < n:
                    b = src[i]
                    i += 1
                    match_len += b
                    if b != 0xFF:
                        break
            if len(out) + match_len > dest_size:
                raise ValueError('lz4: block decodes to more than its declared size')
            # Byte-by-byte copy so overlapping windows (RLE-style runs) work.
            for _ in range(match_len):
                out.append(out[-offset])
            if len(out) >= dest_size:
                break
        return bytes(out)

    @classmethod
    def _decompress_jsonlz4(cls, path, display_path=None):
        label = display_path or path
        try:
            with open(path, 'rb') as fh:
                magic = fh.read(8)
                if magic != cls._MOZLZ4_MAGIC:
                    log.warning(f' - {label}: not a mozLz40 file (magic={magic!r})')
                    return None
                size_bytes = fh.read(4)
                if len(size_bytes) != 4:
                    return None
                dest_size = struct.unpack('<I', size_bytes)[0]
                if dest_size > cls._MOZLZ4_MAX_SIZE:
                    log.warning(f' - {label}: not decompressed, it declares a decoded size of '
                                f'{dest_size} bytes and the most accepted is {cls._MOZLZ4_MAX_SIZE}')
                    return None
                payload = fh.read()
        except OSError as e:
            log.warning(f' - Could not read {label}: {e}')
            return None
        try:
            return cls._lz4_block_decompress(payload, dest_size)
        except Exception as e:
            log.warning(f' - LZ4 decompress failed for {label}: {e}')
            return None

    # signedState integers from mozapps/extensions/AddonManager.sys.mjs.
    _ADDON_SIGNED_STATES = {
        -2: 'Broken',
        -1: 'Unknown',
        0: 'Missing',
        1: 'Preliminary',
        2: 'Signed',
        3: 'System',
        4: 'Privileged',
    }

    def get_extensions(self, path, filename='extensions.json'):
        full_path = os.path.join(path, filename)
        log.info(f'Installed extensions from {filename}:')
        if not os.path.isfile(full_path):
            log.info(f' - {full_path} not present')
            return 0

        try:
            with open(self._stage_file(full_path), 'r', encoding='utf-8', errors='replace') as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError) as e:
            log.error(f' - Could not read {full_path}: {e}')
            return None

        results = []
        for addon in data.get('addons', []):
            ext_id = addon.get('id') or ''
            version = addon.get('version') or ''
            addon_type = addon.get('type') or ''
            active = addon.get('active')
            user_disabled = addon.get('userDisabled')
            app_disabled = addon.get('appDisabled')
            signed_state_raw = addon.get('signedState')
            signed_state = self._ADDON_SIGNED_STATES.get(
                signed_state_raw, f'Unknown ({signed_state_raw})')
            source_uri = addon.get('sourceURI') or ''
            location = addon.get('location') or ''
            on_disk_path = addon.get('path') or ''
            root_uri = addon.get('rootURI') or ''
            install_ms = addon.get('installDate') or 0
            update_ms = addon.get('updateDate') or 0

            default_locale = addon.get('defaultLocale') or {}
            name = default_locale.get('name') or ext_id
            description = default_locale.get('description') or ''

            user_perms = addon.get('userPermissions') or {}
            perms_list = list(user_perms.get('permissions', []))
            origins_list = list(user_perms.get('origins', []))
            permissions_str = json.dumps({
                'permissions': perms_list, 'origins': origins_list
            }) if (perms_list or origins_list) else ''

            # Compact manifest summary; full extension manifests can be 500KB.
            manifest_summary = {
                'id': ext_id,
                'version': version,
                'type': addon_type,
                'active': active,
                'userDisabled': user_disabled,
                'appDisabled': app_disabled,
                'signedState': signed_state,
                'sourceURI': source_uri,
                'installLocation': location,
                'path': on_disk_path,
                'rootURI': root_uri,
                'installDate': install_ms,
                'updateDate': update_ms,
            }

            if user_disabled:
                state = 'Disabled by user'
            elif app_disabled:
                state = 'Disabled by Firefox'
            elif active:
                state = 'Enabled'
            elif active is False:
                state = 'Not active'
            else:
                state = None

            # Also set the fields Chrome fills from Secure Preferences, so the
            # Extensions worksheet shows them for both browsers.
            ext = Firefox.BrowserExtension(
                profile=self.profile_path,
                ext_id=ext_id,
                name=name,
                description=description,
                version=version,
                permissions=permissions_str,
                manifest=json.dumps(manifest_summary),
                install_time=utils.to_datetime(install_ms, self.timezone, unit='unix_ms') if install_ms else None,
                update_time=utils.to_datetime(update_ms, self.timezone, unit='unix_ms') if update_ms else None,
                location=location or None,
                state=state,
            )
            ext.signed_state = signed_state if signed_state_raw is not None else None
            results.append(ext)

        # No 'presentation': the Extensions worksheet renders both browsers' extensions.
        self.installed_extensions = {'data': results}
        return len(results)

    # Firefox 'sizemode' -> the Chrome-style window state labels the Sessions sheet uses.
    SESSIONSTORE_SIZEMODES = {
        'normal': 'Normal', 'minimized': 'Minimized',
        'maximized': 'Maximized', 'fullscreen': 'Fullscreen',
    }

    @staticmethod
    def _window_signature(window):
        """Content identity of a window: what it was showing, ignoring when.

        Deliberately excludes lastAccessed. Firefox rewrites recovery.jsonlz4 every few
        seconds, so the same tab layout is saved repeatedly with a *different* focus time
        each time. Keying on content collapses the repeated layout on the Sessions sheet
        while those differing timestamps stay intact as separate Timeline events.
        """
        tabs = []
        for tab in window.get('tabs', []) or []:
            urls = tuple(e.get('url') for e in (tab.get('entries') or []) if e.get('url'))
            tabs.append((urls, tab.get('index'), bool(tab.get('pinned'))))
        return repr(tabs)

    @staticmethod
    def _collapse_duplicate_session_items(items):
        """Merge session rows that describe the same event in more than one snapshot.

        The key keeps the timestamp, so a tab re-focused between saves stays as separate
        events -- Firefox rewrites recovery.jsonlz4 every few seconds and those differing
        lastAccessed values are real. Only genuinely identical rows merge, and the merged
        row lists every snapshot it was found in rather than losing that provenance.
        """
        merged = {}
        for item in items:
            key = (item.row_type, item.url, item.timestamp,
                   item.session_id, item.nav_index)
            kept = merged.get(key)
            if kept is None:
                merged[key] = item
                item.source_item = [item.source_item]
            elif item.source_item not in kept.source_item:
                kept.source_item.append(item.source_item)

        collapsed = list(merged.values())
        for item in collapsed:
            item.source_item = ', '.join(item.source_item)
        return collapsed

    def _walk_closed_tab(self, closed, window_id, source_label, source_item, results,
                         structure, occurrences):
        """Record one of a window's closed tabs: one Timeline event, plus its history.

        Closing a tab is one event at one time, closedAt. Only the entry the tab was
        showing then goes on the Timeline, dated to the close; the rest of its
        back/forward history is structure, like an open tab's, and goes on the Sessions
        sheet and into the window records. Dating every entry to the close, as before,
        turned one close into a row per page, each implying that page was open when the
        tab closed.

        _closedTabs is newest first, so a tab's position in it shifts as more tabs close
        and is no identity. The same closed tab, saved in several snapshots, is
        recognised by its close time, selected entry, pinned flag and history, recorded
        once with every snapshot it survives in, and given one id, so its Timeline rows
        from each snapshot collapse. Neither Firefox's closedId nor the window is part of
        that, since either would split one tab in two: closedId can be renumbered
        between sessions, and a window is recognised by its open tabs, so it gets a new
        id when those change. The tab is listed under the window it was first seen in.
        Two different closures alike in all of that would have to close in the same
        millisecond in different windows.

        Tabs alike in all of it, such as several new-tab pages closed together, are told
        apart by their order in the snapshot: `occurrences` counts each within one
        snapshot, so the second is never merged into the first. Two such tabs are
        indistinguishable, so which of them a later snapshot holds cannot matter.

        A tab with no close time is not matched across snapshots. Without one, the same
        closure saved again and a later closure of the same pages look alike, and
        merging them would name a snapshot as backing a closure it may not hold. It is
        recorded once per snapshot, each with that snapshot alone.
        """
        state = closed.get('state') or {}
        # Keyed by Firefox's own position in the history, which state.index refers to.
        entries = {nav_idx: entry
                   for nav_idx, entry in enumerate(state.get('entries') or [])
                   if entry.get('url')}
        if not entries:
            return
        structure['entries_seen'] += len(entries)

        # The entry showing when the tab closed: state.index is 1-based. Without a usable
        # one, the last entry, which is what Firefox restores.
        index = state.get('index')
        if isinstance(index, int) and index - 1 in entries:
            selected = index - 1
        else:
            selected = max(entries)
            if index is not None:
                log.debug(f' - A closed tab in {source_item} has state.index {index!r}, which is not an '
                          f'entry with a URL; showing its last entry ({selected + 1}) instead')

        ts_ms = closed.get('closedAt')
        closed_at = None
        if ts_ms:
            # Firefox saves closedAt as Unix milliseconds (Date.now()), so it is converted
            # as exactly that. to_datetime guesses the unit from the size of the number
            # and turns what it can't place into 1970-01-01 or 9999-12-31, either of
            # which would put a false close on the Timeline. Only a number is a time.
            if isinstance(ts_ms, (int, float)) and not isinstance(ts_ms, bool):
                try:
                    closed_at = utils.UNIX_EPOCH + datetime.timedelta(milliseconds=ts_ms)
                    if self.timezone is not None:
                        closed_at = closed_at.astimezone(self.timezone)
                    closed_at = utils.with_precision(closed_at, 'ms')
                except (ValueError, OverflowError):
                    closed_at = None
            if closed_at is None:
                # Recorded without a time, not dropped, and said so.
                log.warning(f' - A closed tab in {source_item} has a closedAt that is not '
                            f'a time ({ts_ms!r}); it is recorded without a close time')

        # As saved: None when Firefox did not say, rather than False.
        pinned = state.get('pinned')
        pinned = pinned if isinstance(pinned, bool) else None

        closed_tabs = structure.setdefault('closed_tabs', {})
        seen = structure.setdefault('closed_tab_ids', {})
        # As text, so a field of any JSON type, however malformed, can be part of it.
        # A closed tab's saved state doesn't change, so pinned is part of it too. With no
        # close time, the snapshot is: such a tab is matched only within one snapshot.
        content = json.dumps(
            [ts_ms, selected, pinned,
             source_label if closed_at is None else None,
             [[nav_idx, e.get('url'), e.get('title')] for nav_idx, e in entries.items()]],
            sort_keys=True, default=repr)
        occurrence = occurrences.get(content, 0)
        occurrences[content] = occurrence + 1
        signature = (content, occurrence)
        tab_id = seen.get(signature)

        if tab_id is None:
            tab_id = f'{window_id}.closed{len(seen)}'
            seen[signature] = tab_id
            closed_tabs[tab_id] = {
                'window_id': window_id,
                'closed_at': closed_at,
                'selected_nav_index': selected,
                'pinned': pinned,
                'sources': [source_label],
            }
            structure['tab_nav_stacks'][tab_id] = {
                nav_idx: (entry.get('url'), entry.get('title') or '', None)
                for nav_idx, entry in entries.items()}
            current = entries[selected]
            structure['tab_current_urls'][tab_id] = (current.get('url'),
                                                     current.get('title') or '')
        elif source_label not in closed_tabs[tab_id]['sources']:
            closed_tabs[tab_id]['sources'].append(source_label)

        # Without a close time there is no event to report; the tab is still recorded
        # above, rather than dropped or dated to the epoch.
        if not closed_at:
            return
        entry = entries[selected]
        item = Firefox.SessionItem(
            profile=self.profile_path,
            url=entry.get('url'),
            title=entry.get('title') or '',
            timestamp=closed_at,
            session_id=tab_id,
            nav_index=selected,
            referrer_url=entry.get('referrer') or '',
            original_request_url=entry.get('originalURI'),
            source_path=source_item,
        )
        item.row_type = 'session (closed tab)'
        item.value = ''
        item.source_item = source_item
        item.transition_type = 'closed'
        item.window_id = closed_tabs[tab_id]['window_id']
        results.append(item)

    def _walk_sessionstore(self, doc, source_label, source_item, results, structure,
                           seen_windows):
        """Parse one sessionstore document into Timeline items and session structure.

        A tab's back/forward entries are structural, not events: Firefox records
        lastAccessed on the *tab*, so only the selected entry has a real time. Those
        entries are rendered on the Sessions sheet (grouped window -> tab -> nav stack,
        ordered by nav index), which is why they no longer need a timestamp at all.
        Only entries that carry a genuine timestamp are also emitted to the Timeline.

        A profile keeps several sessionstore snapshots (current, previous, recovery,
        recovery.bak, upgrade-*) and they overlap heavily -- often the same window saved
        moments apart. Windows are therefore keyed by content: the first snapshot to show
        a given layout defines it, and later snapshots holding the same layout only add
        their filename to its provenance. Snapshots whose content genuinely differs (an
        upgrade snapshot weeks older, say) still get their own window, so nothing is
        merged into a state that never existed.
        """

        def _emit_entries(entries, window_id, tab_id, selected_index,
                          tab_last_accessed_ms, skip_structure=False):
            nav_stack = {}
            for nav_idx, entry in enumerate(entries or []):
                url = entry.get('url')
                if not url:
                    continue
                title = entry.get('title') or ''
                referrer = entry.get('referrer') or entry.get('originalURI') or ''
                is_selected = nav_idx + 1 == selected_index

                # The Sessions sheet orders the stack by nav index, so it needs no time.
                nav_stack[nav_idx] = (url, title, None)
                structure['entries_seen'] += 1

                # Only the selected entry has a real timestamp (the tab's lastAccessed);
                # the rest would have to invent one, so they stay off the Timeline.
                if not (is_selected and tab_last_accessed_ms):
                    continue

                item = Firefox.SessionItem(
                    profile=self.profile_path,
                    url=url,
                    title=title,
                    timestamp=utils.to_datetime(tab_last_accessed_ms, self.timezone, unit='unix_ms'),
                    session_id=tab_id,
                    nav_index=nav_idx,
                    referrer_url=referrer,
                    original_request_url=entry.get('originalURI'),
                    source_path=source_item,
                )
                # The snapshot file is already reported in Source Item; keeping it out of
                # row_type stops each upgrade.jsonlz4-<ts> minting its own type string.
                item.row_type = 'session (open tab)'
                item.value = ''
                item.source_item = source_item
                item.transition_type = 'selected'
                item.window_id = window_id
                results.append(item)

            if nav_stack and not skip_structure:
                structure['tab_nav_stacks'][tab_id] = nav_stack
                sel_nav = (selected_index - 1) if selected_index else None
                current = nav_stack.get(sel_nav) or nav_stack[max(nav_stack)]
                structure['tab_current_urls'][tab_id] = (current[0], current[1])

        # Per snapshot: how many closed tabs alike in everything have been seen so far.
        closed_tab_occurrences = {}
        for w_idx, window in enumerate(doc.get('windows', []) or []):
            signature = self._window_signature(window)
            known = seen_windows.get(signature)
            if known:
                # Same layout as a window already recorded; note this snapshot as another
                # place it survives rather than drawing it a second time.
                window_id = known
                sources = structure['windows'][window_id]['sources']
                if source_label not in sources:
                    sources.append(source_label)
            else:
                window_id = f'w{len(seen_windows)}'
                seen_windows[signature] = window_id
                width, height = window.get('width'), window.get('height')
                bounds = ''
                if width and height:
                    bounds = (f'{width}x{height} at '
                              f'({window.get("screenX", 0)},{window.get("screenY", 0)})')
                structure['windows'][window_id] = {
                    'type': 'Normal',
                    'show_state': self.SESSIONSTORE_SIZEMODES.get(
                        window.get('sizemode'), window.get('sizemode') or '?'),
                    'bounds': bounds,
                    'rect': ({'x': window.get('screenX', 0), 'y': window.get('screenY', 0),
                              'width': width, 'height': height} if width and height else None),
                    'selected_tab_index': (window.get('selected') or 0) - 1,
                    'sources': [source_label],
                }

            for t_idx, tab in enumerate(window.get('tabs', []) or []):
                tab_id = f'{window_id}.t{t_idx}'
                if not known:
                    structure['tabs'][tab_id] = {
                        'window_id': window_id,
                        'index': t_idx,
                        'pinned': bool(tab.get('pinned')),
                        'selected_nav_index': (tab.get('index') or 0) - 1,
                    }
                # Still walked when the layout is already known: the nav stack is
                # unchanged, but lastAccessed may differ, and that is a real event.
                _emit_entries(
                    tab.get('entries', []), window_id, tab_id,
                    tab.get('index'), tab.get('lastAccessed'), skip_structure=known)

            for closed in window.get('_closedTabs', []) or []:
                self._walk_closed_tab(closed, window_id, source_label, source_item,
                                      results, structure, closed_tab_occurrences)

        for cw_idx, cwin in enumerate(doc.get('_closedWindows', []) or []):
            for t_idx, tab in enumerate(cwin.get('tabs', []) or []):
                ts_ms = tab.get('lastAccessed')
                for nav_idx, entry in enumerate(tab.get('entries', []) or []):
                    url = entry.get('url')
                    if not url:
                        continue
                    structure['entries_seen'] += 1
                    if not ts_ms:
                        continue
                    item = Firefox.SessionItem(
                        profile=self.profile_path,
                        url=url,
                        title=entry.get('title') or '',
                        timestamp=utils.to_datetime(ts_ms, self.timezone, unit='unix_ms'),
                        # No snapshot label: the same closed window recurs across
                        # snapshots, and identical rows are collapsed below.
                        session_id=f'closedwin{cw_idx}.t{t_idx}',
                        nav_index=nav_idx,
                        referrer_url=entry.get('referrer') or '',
                        original_request_url=entry.get('originalURI'),
                        source_path=source_item,
                    )
                    item.row_type = 'session (closed window)'
                    item.value = ''
                    item.source_item = source_item
                    item.transition_type = 'closed'
                    item.window_id = f'closedwin{cw_idx}'
                    results.append(item)

    def get_sessionstore(self, path):
        # sessionstore-backups/ rotates: recovery.jsonlz4 (live), recovery.baklz4
        # (previous live), previous.jsonlz4 (last clean close), upgrade.jsonlz4-<ts>
        # (per-upgrade snapshot, often preserves state from older Firefox versions).
        results = []
        unparsed = ParseFailures('Sessions')
        log.info('Sessionstore items:')

        candidates = []
        primary = os.path.join(path, 'sessionstore.jsonlz4')
        if os.path.isfile(primary):
            candidates.append((primary, 'current'))

        backups_dir = os.path.join(path, 'sessionstore-backups')
        if os.path.isdir(backups_dir):
            for name in sorted(os.listdir(backups_dir)):
                full = os.path.join(backups_dir, name)
                if not os.path.isfile(full):
                    continue
                if not (name.endswith('.jsonlz4') or name.endswith('.baklz4')
                        or '.jsonlz4-' in name):
                    continue
                candidates.append((full, name))

        if not candidates:
            log.info(' - No sessionstore files found')
            return 0

        # Snapshots overlap heavily, so every window is merged into one structure keyed
        # by content; seen_windows maps a layout signature to the window that owns it.
        structure = {
            'browser': 'Firefox',
            'windows': {}, 'tabs': {}, 'tab_groups': {},
            'active_window': None, 'tab_current_urls': {}, 'tab_nav_stacks': {},
            # Closed tabs, by window: their close time and history (#327). Kept apart
            # from 'tabs', which holds a window's open tabs.
            'closed_tabs': {}, 'closed_tab_ids': {},
            'entries_seen': 0,
        }
        seen_windows = {}

        for full_path, label in candidates:
            staged = full_path
            try:
                staged = self._stage_file(full_path)
                raw = self._decompress_jsonlz4(staged, display_path=full_path)
                if raw is None:
                    unparsed.source(full_path, 'could not be decompressed (invalid mozLz40)')
                    continue
                doc = json.loads(raw)
            except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
                unparsed.source(full_path, f'could not be parsed ({e})')
                continue
            finally:
                if staged != full_path:
                    try:
                        os.remove(staged)
                    except OSError:
                        pass
            source_item = utils.relpath(full_path, self.profile_path)
            before = structure['entries_seen']
            windows_before = len(seen_windows)
            self._walk_sessionstore(doc, label, source_item, results, structure,
                                    seen_windows)
            if label == 'current':
                selected = doc.get('selectedWindow')
                if selected:
                    live = self._window_signature(
                        (doc.get('windows') or [{}])[selected - 1])
                    structure['active_window'] = seen_windows.get(live)
            log.info(f' - {label}: parsed {structure["entries_seen"] - before} entries, '
                     f'{len(seen_windows) - windows_before} new window(s)')

        # Record where each window survives; the Sessions sheet renders this beside the
        # window heading, so a layout saved to several snapshots is stated, not repeated.
        for window in structure['windows'].values():
            window['app_name'] = f'seen in: {", ".join(window.pop("sources"))}'
        # Only for recognising a closed tab across snapshots while they are walked.
        structure.pop('closed_tab_ids', None)

        deduped = self._collapse_duplicate_session_items(results)

        entries_seen = structure.pop('entries_seen')
        if structure['tabs'] or structure['closed_tabs']:
            self.session_structure = structure

        # Most navigation entries have no timestamp of their own and are rendered on the
        # Sessions sheet only, so count what was parsed rather than what reached the
        # Timeline.
        log.info(f' - Parsed {entries_seen} entries from {len(candidates)} snapshot(s) '
                 f'into {len(structure["windows"])} distinct window(s); '
                 f'{len(deduped)} timeline row(s) after collapsing '
                 f'{len(results) - len(deduped)} duplicate(s)')
        self.parsed_artifacts.extend(deduped)
        return unparsed.result(entries_seen)

    def get_bookmark_backups(self, path):
        # Firefox writes a fresh jsonlz4 snapshot of the bookmark tree daily and
        # keeps ~10 rolling backups; deleted bookmarks survive in older snapshots.
        backups_dir = os.path.join(path, 'bookmarkbackups')
        log.info('Bookmark backups:')
        if not os.path.isdir(backups_dir):
            log.info(f' - {backups_dir} not present')
            return 0

        zero_ts = datetime.datetime.fromtimestamp(0, datetime.timezone.utc)
        results = []
        unparsed = ParseFailures('Bookmark Backups')

        def _walk(node, parent_title, snapshot_label, source_item):
            type_code = node.get('typeCode')
            title = node.get('title') or ''
            date_added = node.get('dateAdded') or 0
            last_modified = node.get('lastModified') or date_added
            ts = utils.to_datetime(date_added, self.timezone, unit='unix_us') if date_added else zero_ts
            mod_ts = utils.to_datetime(last_modified, self.timezone, unit='unix_us') if last_modified else ts

            if type_code == 1:
                url = node.get('uri') or node.get('url') or ''
                item = Firefox.BookmarkItem(
                    profile=self.profile_path,
                    date_added=ts,
                    name=title,
                    url=url,
                    parent_folder=parent_title,
                )
                item.row_type = f'bookmark (backup, {snapshot_label})'
                item.source_item = source_item
                results.append(item)
            elif type_code == 2:
                # Skip the synthetic top-level roots (parent_title empty for menu/toolbar/etc).
                if parent_title:
                    item = Firefox.BookmarkFolderItem(
                        profile=self.profile_path,
                        date_added=ts,
                        date_modified=mod_ts,
                        name=title,
                        parent_folder=parent_title,
                    )
                    item.row_type = f'bookmark folder (backup, {snapshot_label})'
                    item.source_item = source_item
                    results.append(item)
                next_parent = title or parent_title
                for child in node.get('children', []) or []:
                    _walk(child, next_parent, snapshot_label, source_item)

        for name in sorted(os.listdir(backups_dir)):
            full = os.path.join(backups_dir, name)
            if not (name.endswith('.jsonlz4') or name.endswith('.json')):
                continue
            if not os.path.isfile(full):
                continue
            staged = full
            try:
                staged = self._stage_file(full)
                if name.endswith('.jsonlz4'):
                    raw = self._decompress_jsonlz4(staged, display_path=full)
                    if raw is None:
                        unparsed.source(full, 'could not be decompressed (invalid mozLz40)')
                        continue
                    doc = json.loads(raw)
                else:
                    with open(staged, 'r', encoding='utf-8', errors='replace') as fh:
                        doc = json.load(fh)
            except (json.JSONDecodeError, OSError) as e:
                unparsed.source(full, f'could not be parsed ({e})')
                continue
            finally:
                if staged != full:
                    try:
                        os.remove(staged)
                    except OSError:
                        pass
            source_item = utils.relpath(full, self.profile_path)
            before = len(results)
            for child in doc.get('children', []) or []:
                _walk(child, '', name, source_item)
            log.info(f' - {name}: {len(results) - before} entries')

        log.info(f' - Parsed {len(results)} items total')
        self.parsed_artifacts.extend(results)
        return unparsed.result(len(results))

    def get_favicons(self, path, database='favicons.sqlite'):
        # favicons.sqlite survives 'Clear History' on places.sqlite, so pages
        # appear here even after the user wiped them from history.
        results = []
        log.info(f'Favicon items from {database}:')

        conn = self._open(path, database)
        if not conn:
            return None

        try:
            cursor = conn.cursor()
            try:
                cursor.execute(
                    "SELECT p.page_url, i.icon_url, i.width, i.expire_ms "
                    "FROM moz_pages_w_icons p "
                    "JOIN moz_icons_to_pages m ON p.id = m.page_id "
                    "JOIN moz_icons i ON i.id = m.icon_id"
                )
            except Exception as e:
                log.error(f' - Could not query favicons: {e}')
                return None

            source_item = utils.relpath(os.path.join(path, database), self.profile_path)
            zero_ts = datetime.datetime.fromtimestamp(0, datetime.timezone.utc)

            for row in cursor:
                expire_ms = row.get('expire_ms') or 0
                if expire_ms:
                    expire_dt = utils.to_datetime(expire_ms, self.timezone, unit='unix_ms')
                else:
                    expire_dt = zero_ts

                icon_url = row.get('icon_url') or ''
                width = row.get('width') or 0
                # 'fake-favicon-uri:' is Firefox-synthetic; no forensic value.
                if icon_url.startswith('fake-favicon-uri:'):
                    continue

                item = Firefox.URLItem(
                    profile=self.profile_path,
                    visit_id=None,
                    url=row.get('page_url'),
                    title=None,
                    visit_time=expire_dt,
                    last_visit_time=expire_dt,
                    visit_count=None,
                    typed_count=None,
                    from_visit=None,
                    transition=None,
                    hidden=None,
                    favicon_id=None,
                )
                item.row_type = 'url (from favicons)'
                item.transition_friendly = 'Recovered from favicons cache'
                item.interpretation = (
                    f'Icon: {icon_url} ({width}px); page survived in '
                    f'favicons.sqlite (history may have been cleared)'
                )
                item.source_item = source_item
                results.append(item)

            self.parsed_artifacts.extend(results)
            return len(results)
        finally:
            conn.close()

    # bounce-tracking-protection.sqlite.sites.entryType: EntryType in
    # BounceTrackingProtectionStorage.h.
    _BOUNCE_ENTRY_TYPES = {
        0: 'Bounce tracker',
        1: 'User activation',
    }

    # protections.sqlite.events.type: the _ID constants in nsITrackingDBService.idl.
    _PROTECTION_EVENT_TYPES = {
        0: 'Other cookie',
        1: 'Tracking content',
        2: 'Tracking cookie',
        3: 'Cryptominer',
        4: 'Fingerprinter',
        5: 'Social tracker',
        6: 'Suspicious fingerprinter',
        7: 'Bounce tracker',
    }

    def get_bounce_tracking(self, path, database='bounce-tracking-protection.sqlite'):
        results = []
        log.info(f'Bounce tracking items from {database}:')

        conn = self._open(path, database)
        if not conn:
            return None

        try:
            cursor = conn.cursor()
            try:
                cursor.execute(
                    "SELECT originAttributeSuffix, siteHost, entryType, timeStamp "
                    "FROM sites"
                )
            except Exception as e:
                log.error(f' - Could not query bounce-tracking state: {e}')
                return None

            source_item = utils.relpath(os.path.join(path, database), self.profile_path)
            for row in cursor:
                ts = utils.to_datetime(row.get('timeStamp'), self.timezone, unit='unix_us')
                entry_type = row.get('entryType')
                entry_label = self._BOUNCE_ENTRY_TYPES.get(
                    entry_type, f'Unknown ({entry_type})')
                origin_suffix = row.get('originAttributeSuffix') or ''
                interp_parts = [f'entryType={entry_label}']
                if origin_suffix:
                    interp_parts.append(f'originAttributeSuffix={origin_suffix}')

                item = Firefox.SiteSetting(
                    profile=self.profile_path,
                    url=row.get('siteHost'),
                    timestamp=ts,
                    key='bounce-tracking',
                    value=entry_label,
                    interpretation='; '.join(interp_parts),
                )
                item.row_type = 'site setting (bounce tracking)'
                item.name = 'bounce-tracking'
                item.value = entry_label
                item.source_item = source_item
                results.append(item)

            self.parsed_artifacts.extend(results)
            return len(results)
        finally:
            conn.close()

    def get_content_blocking(self, path, database='protections.sqlite'):
        # Aggregate daily counters: (date, category, count).
        results = []
        log.info(f'Content-blocking items from {database}:')

        conn = self._open(path, database)
        if not conn:
            return None

        try:
            cursor = conn.cursor()
            try:
                cursor.execute("SELECT type, count, timestamp FROM events")
            except Exception as e:
                log.error(f' - Could not query content-blocking events: {e}')
                return None

            source_item = utils.relpath(os.path.join(path, database), self.profile_path)
            for row in cursor:
                # `timestamp` is a TEXT date like '2025-09-15'.
                ts_raw = row.get('timestamp') or ''
                try:
                    ts = datetime.datetime.strptime(ts_raw, '%Y-%m-%d').replace(
                        tzinfo=datetime.timezone.utc)
                    if self.timezone:
                        ts = ts.astimezone(self.timezone)
                except (ValueError, TypeError):
                    ts = datetime.datetime.fromtimestamp(0, datetime.timezone.utc)

                type_int = row.get('type')
                type_label = self._PROTECTION_EVENT_TYPES.get(
                    type_int, f'Unknown ({type_int})')
                count = row.get('count') or 0

                item = Firefox.SiteSetting(
                    profile=self.profile_path,
                    url='<aggregate daily counter>',
                    timestamp=ts,
                    key='content-blocking',
                    value=f'{type_label} blocked: {count}',
                    interpretation=f'On {ts_raw}, Firefox blocked {count} {type_label.lower()}(s) sitewide',
                )
                item.row_type = 'site setting (content blocking)'
                item.name = 'content-blocking'
                item.value = f'{type_label} blocked: {count}'
                item.source_item = source_item
                results.append(item)

            self.parsed_artifacts.extend(results)
            return len(results)
        finally:
            conn.close()

    @staticmethod
    def _parse_cache2_meta_at(hdr):
        # Parse a metadata header tuple starting at the byte immediately after
        # the u32 CRC. Returns (fields_dict, header_size) or None.
        if len(hdr) < 28:
            return None
        try:
            version, fetch_count, last_fetched, last_modified, frecency, expiration, key_size = \
                struct.unpack('>IIIIIII', hdr[:28])
        except struct.error:
            return None
        if version >= 2:
            if len(hdr) < 32:
                return None
            flags = struct.unpack('>I', hdr[28:32])[0]
            header_size = 32
        else:
            flags = None
            header_size = 28
        if key_size == 0 or key_size > 64 * 1024:
            return None
        if header_size + key_size + 1 > len(hdr):
            return None
        return ({
            'version': version,
            'fetch_count': fetch_count,
            'last_fetched': last_fetched,
            'last_modified': last_modified,
            'frecency': frecency,
            'expiration': expiration if expiration else None,
            'flags': flags,
            'key_size': key_size,
        }, header_size)

    @staticmethod
    def _parse_cache2_elements(blob):
        # response-head is itself a CRLF-joined HTTP block stored under the
        # name 'response-head'. Other names (last-accessed, frecency, etc.)
        # are short scalars.
        elements = {}
        parts = blob.split(b'\x00')
        i = 0
        while i + 1 < len(parts):
            name = parts[i].decode('utf-8', errors='replace')
            value = parts[i + 1].decode('utf-8', errors='replace')
            if name:
                elements[name] = value
            i += 2
        return elements

    @staticmethod
    def _split_response_head(response_head):
        """The status line, the headers as a dict for lookups, and every header as a
        (name, value) pair in order. The dict keeps one value per name; the pairs keep
        a header sent more than once, which is what the output writes.

        The pairs are None when there is no response head: the headers were not
        recovered, which the output must not show as a response that carried none."""
        status_line = None
        headers = {}
        pairs = [] if response_head else None
        if response_head:
            lines = response_head.replace('\r\n', '\n').split('\n')
            status_line = lines[0].strip() if lines else None
            for line in lines[1:]:
                if ':' not in line:
                    continue
                name, _, value = line.partition(':')
                if name.strip():
                    headers[name.strip().lower()] = value.strip()
                    pairs.append((name.strip().lower(), value.strip()))
        return status_line, headers, pairs

    # Best-effort regex-based recovery for entries whose metadata block has
    # been zeroed or corrupted by forensic acquisition. We try to pull a URL,
    # partition key, HTTP response headers, and net-response-time telemetry
    # straight out of the file's bytes.
    _CACHE2_KEY_URL_RE = re.compile(rb'(?:[\t:])(https?://[\x21-\x7e]{3,2000})')
    _CACHE2_PART_KEY_RE = re.compile(rb'\^partitionKey=%28([^%]+)%2C([^%]+)%29')
    _CACHE2_HEADER_RE = re.compile(
        rb'(content-type|content-length|content-encoding|cache-control|'
        rb'date|etag|last-modified|server|location|set-cookie|vary|age|expires|'
        rb'strict-transport-security|x-content-type-options|x-frame-options):'
        rb'\s*([^\r\n\x00]{1,500})', re.IGNORECASE)
    _CACHE2_TIMING_RE = re.compile(rb'net-response-time-on(start|stop)\x00(\d{1,8})')
    _CACHE2_STATUSLINE_RE = re.compile(rb'HTTP/1\.[01] (\d{3})')

    @classmethod
    def _cache2_regex_recover(cls, buf):
        out = {}
        m = cls._CACHE2_KEY_URL_RE.search(buf)
        if m:
            out['url'] = m.group(1).rstrip(b'\x00').decode(
                'utf-8', errors='replace')
        pk = cls._CACHE2_PART_KEY_RE.search(buf)
        if pk:
            out['partition_scheme'] = pk.group(1).decode(
                'utf-8', errors='replace')
            out['partition_host'] = pk.group(2).decode(
                'utf-8', errors='replace')
        headers = {}
        for name, value in cls._CACHE2_HEADER_RE.findall(buf):
            k = name.lower().decode('ascii')
            v = value.decode('utf-8', errors='replace').strip()
            if k not in headers and v:
                headers[k] = v
        if headers:
            out['headers'] = headers
        timing = {}
        for phase, ms in cls._CACHE2_TIMING_RE.findall(buf):
            timing[phase.decode('ascii')] = int(ms)
        if timing:
            out['timing'] = timing
        sl = cls._CACHE2_STATUSLINE_RE.search(buf)
        if sl:
            out['status'] = int(sl.group(1))
        return out

    @classmethod
    def _cache2_backscan_meta(cls, buf):
        # When the trailer u32 is corrupt or key_size is garbage, the real
        # metadata block may still be intact inside the file. The block starts
        # with u32 CRC | u32 version (small int: 1, 2, or 3). Look for those
        # version bytes in the back half and validate the candidate header.
        size = len(buf)
        if size < 64:
            return None
        start = size // 2
        # 2010-01-01 to 2100-01-01 in Unix seconds: timestamps outside this
        # range almost always indicate we landed on a random byte, not real
        # metadata.
        TS_LO, TS_HI = 1262304000, 4102444800
        for ver in (3, 2, 1):
            needle = b'\x00\x00\x00' + bytes([ver])
            pos = buf.find(needle, start)
            while pos != -1:
                ms = pos - 4
                if ms < 0:
                    pos = buf.find(needle, pos + 1)
                    continue
                meta = cls._parse_cache2_meta_at(buf[ms + 4:])
                if meta is None:
                    pos = buf.find(needle, pos + 1)
                    continue
                fields, header_size = meta
                if fields['version'] != ver:
                    pos = buf.find(needle, pos + 1)
                    continue
                lf = fields['last_fetched']
                lm = fields['last_modified']
                if not (lf == 0 or TS_LO <= lf <= TS_HI):
                    pos = buf.find(needle, pos + 1)
                    continue
                if not (lm == 0 or TS_LO <= lm <= TS_HI):
                    pos = buf.find(needle, pos + 1)
                    continue
                key_off = ms + 4 + header_size
                key_size = fields['key_size']
                key_bytes = buf[key_off:key_off + key_size]
                # Require a URL marker so we don't latch onto a coincidental
                # version-tag run.
                if b'http' not in key_bytes:
                    pos = buf.find(needle, pos + 1)
                    continue
                elements_blob = buf[key_off + key_size + 1:-4]
                return fields, key_bytes, elements_blob, ms
            # else: keep searching for older versions
        return None

    @classmethod
    def _parse_cache2_entry(cls, path):
        # Layout (big-endian throughout):
        #   [body, length=meta_offset] [chunk_hashes, 2B per CHUNK_SIZE chunk]
        #   [metadata block] [uint32 meta_offset trailer]
        # Metadata block: u32 crc | u32 version | u32 fetch_count | u32 last_fetched
        #   | u32 last_modified | u32 frecency | u32 expiration | u32 key_size
        #   | u32 flags (v2+) | key[key_size] | 0x00 | (name\0value\0)* elements
        try:
            size = os.path.getsize(path)
        except OSError:
            return None
        if size < CACHE2_MIN_ENTRY_SIZE:
            return None

        try:
            with open(path, 'rb') as fh:
                # Multi-MB entries: seek to the metadata block instead of slurping
                # gigabytes of cached video into memory. The strict-parse path
                # avoids reading the whole file; the recovery path needs it.
                if size <= 4 * 1024 * 1024:
                    buf = fh.read()
                    meta_offset = struct.unpack('>I', buf[-4:])[0]
                    if meta_offset < size - 4:
                        n_chunks = (meta_offset + CACHE2_CHUNK_SIZE - 1) // CACHE2_CHUNK_SIZE if meta_offset else 0
                        meta_start = meta_offset + n_chunks * CACHE2_HASH_SIZE
                        meta_block = buf[meta_start:-4]
                    else:
                        meta_block = b''
                else:
                    buf = None
                    fh.seek(-4, os.SEEK_END)
                    meta_offset = struct.unpack('>I', fh.read(4))[0]
                    if meta_offset >= size - 4:
                        return None
                    n_chunks = (meta_offset + CACHE2_CHUNK_SIZE - 1) // CACHE2_CHUNK_SIZE if meta_offset else 0
                    meta_start = meta_offset + n_chunks * CACHE2_HASH_SIZE
                    meta_len = size - meta_start - 4
                    if meta_len <= 0 or meta_len > 64 * 1024 * 1024:
                        return None
                    fh.seek(meta_start)
                    meta_block = fh.read(meta_len)
        except (OSError, struct.error):
            return None

        # ---- Tier A: strict parse ----
        if len(meta_block) >= 32:
            hdr = meta_block[4:]
            meta = cls._parse_cache2_meta_at(hdr)
            if meta is not None:
                fields, header_size = meta
                key_size = fields['key_size']
                key_bytes = hdr[header_size:header_size + key_size]
                elements_blob = hdr[header_size + key_size + 1:]
                elements = cls._parse_cache2_elements(elements_blob)
                response_head = (elements.get('response-head')
                                 or elements.get('original-response-headers') or '')
                status_line, headers, header_pairs = cls._split_response_head(response_head)
                m = _CACHE2_URL_RE.search(key_bytes)
                url = m.group(1).decode('utf-8', errors='replace') if m else \
                    key_bytes.decode('utf-8', errors='replace')
                return {
                    'data_size': meta_offset,
                    'version': fields['version'],
                    'fetch_count': fields['fetch_count'],
                    'last_fetched': fields['last_fetched'],
                    'last_modified': fields['last_modified'],
                    'frecency': fields['frecency'],
                    'expiration': fields['expiration'],
                    'flags': fields['flags'],
                    'key': key_bytes.decode('utf-8', errors='replace'),
                    'url': url,
                    'elements': elements,
                    'status_line': status_line,
                    'headers': headers,
                    'header_pairs': header_pairs,
                    'recovery_state': 'live',
                }

        # ---- Tier B/C: recovery (only attempted on fully-read small files) ----
        if buf is None:
            return None

        back = cls._cache2_backscan_meta(buf)
        if back is not None:
            fields, key_bytes, elements_blob, _ms = back
            elements = cls._parse_cache2_elements(elements_blob)
            response_head = (elements.get('response-head')
                             or elements.get('original-response-headers') or '')
            status_line, headers, header_pairs = cls._split_response_head(response_head)
            # Augment with regex-mined headers if the elements blob was wrecked.
            if not headers:
                regex = cls._cache2_regex_recover(buf)
                headers = regex.get('headers', {})
                if headers:
                    header_pairs = list(headers.items())
            m = _CACHE2_URL_RE.search(key_bytes)
            url = m.group(1).decode('utf-8', errors='replace') if m else \
                key_bytes.decode('utf-8', errors='replace')
            return {
                'data_size': 0,
                'version': fields['version'],
                'fetch_count': fields['fetch_count'],
                'last_fetched': fields['last_fetched'],
                'last_modified': fields['last_modified'],
                'frecency': fields['frecency'],
                'expiration': fields['expiration'],
                'flags': fields['flags'],
                'key': key_bytes.decode('utf-8', errors='replace'),
                'url': url,
                'elements': elements,
                'status_line': status_line,
                'headers': headers,
                'header_pairs': header_pairs,
                'recovery_state': 'recovered (relocated metadata)',
            }

        # ---- Tier D: regex-only recovery ----
        regex = cls._cache2_regex_recover(buf)
        url = regex.get('url')
        headers = regex.get('headers', {})
        timing = regex.get('timing', {})
        if not url and not headers and not timing:
            return None

        part_host = regex.get('partition_host')
        if url:
            if headers:
                rs = 'recovered (url + headers, no metadata)'
            else:
                rs = 'recovered (url only, no metadata)'
        elif headers and timing:
            rs = 'recovered (headers + telemetry, no url)'
        elif headers:
            rs = 'recovered (headers only)'
        else:
            rs = 'recovered (telemetry only)'

        return {
            'data_size': 0,
            'version': None,
            'fetch_count': None,
            'last_fetched': 0,
            'last_modified': 0,
            'frecency': None,
            'expiration': None,
            'flags': None,
            'key': url or '',
            'url': url or '',
            'elements': {},
            'status_line': (f'HTTP/1.1 {regex["status"]}'
                            if 'status' in regex else None),
            'headers': headers,
            # The regex keeps the first value of each name it finds. Finding none is
            # not a response that carried none, so it stays unrecovered (None).
            'header_pairs': list(headers.items()) if headers else None,
            'recovery_state': rs,
            'partition_host': part_host,
            'timing': timing,
        }

    def _resolve_cache_dir(self):
        # Resolution order: user-supplied --cache, profile-adjacent cache2/entries,
        # then OS-specific fallbacks since Firefox splits cache out of the profile
        # on Windows (%LOCALAPPDATA%) and macOS (~/Library/Caches).
        def _entries_under(p):
            if not p or not os.path.isdir(p):
                return None
            # Strip either separator, not just this machine's: a path carrying the
            # target system's separator has to be read the same way here.
            base = os.path.basename(p.rstrip('\\/')).lower()
            if base == 'entries':
                return p
            if base == 'cache2':
                cand = os.path.join(p, 'entries')
                return cand if os.path.isdir(cand) else None
            cand = os.path.join(p, 'cache2', 'entries')
            return cand if os.path.isdir(cand) else None

        cand = _entries_under(self.cache_path)
        if cand:
            return cand

        cand = _entries_under(self.profile_path)
        if cand:
            return cand

        for redirected in redirected_cache_paths(self.profile_path):
            cand = _entries_under(redirected)
            if cand:
                # Outside both the profile and --cache, so the report needs telling
                # how to name it (see WebBrowser.restore_display_paths).
                self.display_path_aliases.append((cand, utils.short_path(cand)))
                log.info(f' - Auto-detected Firefox cache at {cand}')
                return cand

        return None

    def get_cache(self, cache_entries_dir):
        results = []
        unparsed = ParseFailures('Cache')
        log.info(f'Cache items from {cache_entries_dir}:')

        try:
            names = os.listdir(cache_entries_dir)
        except OSError as e:
            log.error(f' - Could not read cache directory: {e}')
            return None

        # Relative to the profile only when the cache is inside it; a cache elsewhere,
        # even in a sibling whose name starts with the profile's, keeps its full path.
        # Full, not as given: a relative path would be relative to the working
        # directory, not the profile, and name the wrong place.
        source_item = (utils.relpath_inside(cache_entries_dir, self.profile_path)
                       or os.path.abspath(cache_entries_dir))
        skipped = 0
        recovery_counts = {}
        for name in names:
            path = os.path.join(cache_entries_dir, name)
            if not os.path.isfile(path):
                continue
            try:
                staged = self._stage_file(path)
            except OSError as e:
                unparsed.source(path, e)
                skipped += 1
                continue
            try:
                parsed = self._parse_cache2_entry(staged)
            finally:
                # Remove each staged cache entry immediately so large cache2 directories
                # do not duplicate gigabytes on disk until profile parsing finishes.
                if staged != path:
                    try:
                        os.remove(staged)
                    except OSError:
                        pass
            if parsed is None:
                unparsed.record(path, 'unparseable cache2 entry')
                skipped += 1
                continue

            # Firefox stores 0 when it recorded no fetch time for an entry. That is an
            # absent value rather than a 1970 fetch, so the entry is left un-timestamped
            # (it sorts to the end of the Timeline) instead of being dated to the epoch.
            raw_last_fetched = parsed.get('last_fetched')
            if not raw_last_fetched:
                request_time = None
            else:
                try:
                    request_time = datetime.datetime.fromtimestamp(
                        raw_last_fetched, datetime.timezone.utc)
                    if self.timezone:
                        request_time = request_time.astimezone(self.timezone)
                except (OSError, OverflowError, ValueError):
                    request_time = None

            content_type = parsed['headers'].get('content-type')
            data_size = parsed['data_size']
            if content_type and data_size:
                data_summary = f'{content_type} ({data_size} bytes)'
            elif content_type:
                data_summary = f'{content_type}'
            elif data_size:
                data_summary = f'{data_size} bytes'
            else:
                data_summary = '<no data>'

            recovery_state = parsed.get('recovery_state', 'live')
            recovery_counts[recovery_state] = recovery_counts.get(recovery_state, 0) + 1

            item = Firefox.CacheItem(
                profile=self.profile_path,
                url=parsed['url'],
                title=None,
                request_time=request_time,
                # Firefox names a cache2 entry file after the SHA-1 of its cache key, so
                # the bare name reads as a hash rather than as the location it is. The
                # label says which it is, and matches the Cache API rows below.
                locations=f'entry: {name}',
                cache_key=parsed['key'],
            )
            if recovery_state == 'live':
                item.row_type = 'cache'
            else:
                item.row_type = f'cache ({recovery_state})'
            item.data_summary = data_summary
            item.http_status = parsed.get('status_line') or None
            # None when the headers were not recovered (''), [] when the response head
            # was and held none ('{}').
            item.http_headers_str = utils.format_http_headers(parsed.get('header_pairs'))
            item.etag = parsed['headers'].get('etag', '') or ''
            item.last_modified = parsed['headers'].get('last-modified', '') or ''
            item.source_item = source_item

            # For regex-only recoveries, the partition host (top-frame site
            # that triggered the request) and net-response telemetry are the
            # primary forensic value. Surface them in the interpretation.
            interp_bits = []
            ph = parsed.get('partition_host')
            if ph:
                interp_bits.append(f'partitionKey host: {ph}')
            timing = parsed.get('timing') or {}
            if timing:
                t_parts = [f'{k}={v}ms' for k, v in sorted(timing.items())]
                interp_bits.append('net-response-time ' + ', '.join(t_parts))
            if interp_bits:
                item.interpretation = '; '.join(interp_bits)

            results.append(item)

        if skipped:
            log.info(f' - Skipped {skipped} unparseable files in cache directory')

        if recovery_counts:
            live_n = recovery_counts.pop('live', 0)
            recovered_total = sum(recovery_counts.values())
            log.info(f' - Parsed {len(results)} items '
                     f'({live_n} live, {recovered_total} recovered)')
            if recovered_total:
                breakdown = ', '.join(
                    f'{n} {state}' for state, n in
                    sorted(recovery_counts.items(), key=lambda kv: -kv[1]))
                log.info(f'   - Recovery breakdown: {breakdown}')

        self.parsed_artifacts.extend(results)
        return unparsed.result(len(results))

    @staticmethod
    def _decode_origin_folder(name):
        # Firefox encodes origins as `https+++host`, `http+++host+port`, etc.
        # We only need a readable approximation; the canonical origin is
        # available from the `database` table inside the SQLite file.
        if '+++' in name:
            scheme, rest = name.split('+++', 1)
            rest = rest.replace('+', ':')
            return f'{scheme}://{rest}'
        return name

    def _decode_ls_value(self, raw, conversion_type, compression_type, source_path):
        # compression_type=1: snappy-compressed value blob.
        # conversion_type=1 (Gecko's UTF16_UTF8): the value was converted to UTF-8 to store it.
        # conversion_type=0 (NONE): the raw UTF-16-LE bytes, which Gecko keeps only for a value
        # that is not well-formed UTF-16 (an unpaired surrogate), so it cannot be converted.
        # See LSValue::InitFromString in Gecko's dom/localstorage/LSValue.cpp.
        data = bytes(raw) if raw is not None else b''

        if compression_type == 1:
            try:
                data = self._snappy_decompress(data)
            except Exception as e:
                log.debug(f'localStorage snappy decompress failed for {source_path}: {e}')
                return f'<snappy decompression failed: {len(data)} bytes>'

        encoding = 'utf-16-le' if conversion_type == 0 else 'utf-8'
        try:
            return data.decode(encoding)
        except UnicodeDecodeError as e:
            log.warning(f'localStorage value in {source_path} is not valid {encoding} ({e}); '
                        f'undecodable bytes are shown as \\x escapes')
            return data.decode(encoding, errors='backslashreplace')

    def _storage_folders(self, storage_path, name):
        """Each site's `name` folder in storage/default, so that a link in one kind of
        storage doesn't stop the others from being read."""
        if utils.outside_link(storage_path, self.evidence_roots):
            return [storage_path]
        try:
            return [os.path.join(storage_path, origin, name) for origin in os.listdir(storage_path)]
        except OSError:
            return [storage_path]

    def get_local_storage(self, path):
        storage_root = os.path.join(path, 'storage', 'default')
        log.info(f'localStorage from {storage_root}:')
        if not os.path.isdir(storage_root):
            log.info(' - storage/default not present')
            return 0

        results = []
        unparsed = ParseFailures('Local Storage')
        origins_seen = 0
        origins_with_data = 0

        for origin_folder in sorted(os.listdir(storage_root)):
            ls_dir = os.path.join(storage_root, origin_folder, 'ls')
            ls_db = os.path.join(ls_dir, 'data.sqlite')
            if not os.path.isfile(ls_db):
                continue
            origins_seen += 1

            conn = utils.open_sqlite_db(self, ls_dir, 'data.sqlite')
            if not conn:
                unparsed.source(f'{origin_folder}/ls/data.sqlite',
                              self.describe_open_failure())
                continue

            try:
                cursor = conn.cursor()
                origin = self._decode_origin_folder(origin_folder)
                try:
                    cursor.execute('SELECT origin FROM database LIMIT 1')
                    row = cursor.fetchone()
                    if row and row.get('origin'):
                        origin = row['origin']
                except Exception:
                    pass

                try:
                    cursor.execute(
                        "SELECT key, utf16_length, conversion_type, "
                        "       compression_type, last_access_time, value "
                        "FROM data"
                    )
                except Exception as e:
                    unparsed.source(f'{origin_folder}/ls/data.sqlite',
                                  f'data table unreadable ({e})')
                    continue

                # Absolute, like every other record's source_path; the profile-relative form
                # is each writer's source_item (see analysis.profile_relative_path).
                source_path = ls_db
                got_any = False
                row_iter = enumerate(cursor)
                while True:
                    try:
                        seq, row = next(row_iter)
                    except StopIteration:
                        break
                    except Exception as e:
                        unparsed.source(f'{origin_folder}/ls/data.sqlite',
                                      f'unreadable partway through; remaining rows '
                                      f'not enumerated ({e})')
                        break
                    key = row.get('key') or ''
                    conv = row.get('conversion_type') or 0
                    comp = row.get('compression_type') or 0
                    raw_value = row.get('value')
                    try:
                        value = self._decode_ls_value(
                            raw_value, conv, comp, source_path)
                    except Exception as e:
                        unparsed.record(f'{origin_folder}/{key}', f'decode failed ({e})')
                        continue

                    last_access_raw = row.get('last_access_time') or 0
                    if last_access_raw:
                        last_modified = utils.to_datetime(
                            last_access_raw, self.timezone)
                    else:
                        # last_access_time=0 is common; fall back to file mtime.
                        try:
                            last_modified = datetime.datetime.fromtimestamp(
                                os.path.getmtime(ls_db), datetime.timezone.utc)
                            if self.timezone:
                                last_modified = last_modified.astimezone(
                                    self.timezone)
                        except OSError:
                            last_modified = None

                    item = Firefox.LocalStorageItem(
                        profile=self.profile_path,
                        origin=origin,
                        key=key,
                        value=value,
                        seq=seq,
                        state='Live',
                        source_path=source_path,
                        last_modified=last_modified,
                    )
                    results.append(item)
                    got_any = True

                if got_any:
                    origins_with_data += 1
            finally:
                conn.close()

        log.info(
            f' - Parsed {len(results)} records from {origins_with_data} '
            f'origins ({origins_seen} scanned)'
        )
        self.parsed_storage.extend(results)
        return unparsed.result(len(results))

    # SCTAG values from mozilla-central/js/src/vm/StructuredClone.cpp StructuredDataType.
    # Tags below SCTAG_HEADER (0xFFF10000) are doubles encoded as their 64-bit IEEE bits.
    _SC_HEADER = 0xFFF10000
    _SC_NULL = 0xFFFF0000
    _SC_UNDEFINED = 0xFFFF0001
    _SC_BOOLEAN = 0xFFFF0002
    _SC_INT32 = 0xFFFF0003
    _SC_STRING = 0xFFFF0004
    _SC_DATE_OBJECT = 0xFFFF0005
    _SC_REGEXP_OBJECT = 0xFFFF0006
    _SC_ARRAY_OBJECT = 0xFFFF0007
    _SC_OBJECT_OBJECT = 0xFFFF0008
    _SC_ARRAY_BUFFER_V2 = 0xFFFF0009
    _SC_BOOLEAN_OBJECT = 0xFFFF000A
    _SC_STRING_OBJECT = 0xFFFF000B
    _SC_NUMBER_OBJECT = 0xFFFF000C
    _SC_BACK_REFERENCE = 0xFFFF000D
    _SC_TYPED_ARRAY_V2 = 0xFFFF0010
    _SC_MAP_OBJECT = 0xFFFF0011
    _SC_SET_OBJECT = 0xFFFF0012
    _SC_END_OF_KEYS = 0xFFFF0013
    _SC_DATA_VIEW_V2 = 0xFFFF0015
    _SC_BIGINT = 0xFFFF001D
    _SC_BIGINT_OBJECT = 0xFFFF001E
    _SC_ARRAY_BUFFER = 0xFFFF001F
    _SC_TYPED_ARRAY = 0xFFFF0020
    _SC_DATA_VIEW = 0xFFFF0021
    _SC_ERROR_OBJECT = 0xFFFF0022
    _SC_TYPED_ARRAY_V1_MIN = 0xFFFF0100
    _SC_TYPED_ARRAY_V1_MAX = 0xFFFF010A

    class _StructuredCloneReader(object):
        # Decode a SpiderMonkey JS_StructuredClone byte stream: sequence of
        # 64-bit LE (tag, data) pairs where the high 32 bits are SCTAG and
        # the low 32 bits are a type-specific payload. Bodies are read inline
        # and padded to an 8-byte boundary between pairs.

        def __init__(self, outer, buf):
            self._sc = outer
            self.buf = buf
            self.pos = 0
            self.objects = []  # back-reference table for SCTAG_BACK_REFERENCE

        def _pair(self):
            if self.pos + 8 > len(self.buf):
                raise ValueError(f'EOF at {self.pos}')
            pair = struct.unpack_from('<Q', self.buf, self.pos)[0]
            self.pos += 8
            return (pair >> 32) & 0xFFFFFFFF, pair & 0xFFFFFFFF, pair

        def _align8(self):
            rem = self.pos % 8
            if rem:
                self.pos += 8 - rem

        def _bytes(self, n):
            if self.pos + n > len(self.buf):
                raise ValueError(f'EOF reading {n} at {self.pos}')
            b = self.buf[self.pos:self.pos + n]
            self.pos += n
            return b

        def _string(self, data):
            # High bit of data = Latin-1 flag; low 31 bits = code-unit count.
            latin1 = (data & 0x80000000) != 0
            length = data & 0x7FFFFFFF
            if latin1:
                s = self._bytes(length).decode('latin-1', errors='replace')
            else:
                s = self._bytes(length * 2).decode('utf-16-le', errors='replace')
            self._align8()
            return s

        def read(self):
            tag, data, pair = self._pair()
            if tag == self._sc._SC_HEADER:
                tag, data, pair = self._pair()
            return self._value(tag, data, pair)

        def _value(self, tag, data, pair):
            sc = self._sc
            if tag < sc._SC_HEADER:
                return struct.unpack('<d', struct.pack('<Q', pair))[0]
            if tag == sc._SC_NULL:
                return None
            if tag == sc._SC_UNDEFINED:
                return '<undefined>'
            if tag == sc._SC_BOOLEAN:
                return bool(data)
            if tag == sc._SC_INT32:
                return struct.unpack('<i', struct.pack('<I', data))[0]
            if tag == sc._SC_STRING:
                return self._string(data)
            if tag == sc._SC_DATE_OBJECT:
                ms = struct.unpack('<d', self._bytes(8))[0]
                # The same naive UTC datetime Chrome's V8 reader returns, so a Date
                # renders the same from either browser. An invalid Date (NaN) or one
                # past Python's years 1 to 9999 has no datetime and keeps its number.
                try:
                    return datetime.datetime(1970, 1, 1) + datetime.timedelta(milliseconds=ms)
                except (OverflowError, ValueError):
                    return f'<Date: {ms} ms>'
            if tag == sc._SC_ARRAY_OBJECT:
                arr = []
                self.objects.append(arr)
                while True:
                    t2, d2, _ = self._pair()
                    if t2 == sc._SC_END_OF_KEYS:
                        break
                    if t2 == sc._SC_INT32:
                        idx = struct.unpack('<i', struct.pack('<I', d2))[0]
                    elif t2 == sc._SC_STRING:
                        idx = self._string(d2)
                    else:
                        idx = f'<idx tag 0x{t2:x}>'
                    t3, d3, p3 = self._pair()
                    val = self._value(t3, d3, p3)
                    if isinstance(idx, int):
                        while len(arr) <= idx:
                            arr.append(None)
                        arr[idx] = val
                    else:
                        arr.append((idx, val))
                return arr
            if tag == sc._SC_OBJECT_OBJECT:
                obj = {}
                self.objects.append(obj)
                while True:
                    t2, d2, _ = self._pair()
                    if t2 == sc._SC_END_OF_KEYS:
                        break
                    if t2 == sc._SC_STRING:
                        key = self._string(d2)
                    elif t2 == sc._SC_INT32:
                        key = struct.unpack('<i', struct.pack('<I', d2))[0]
                    else:
                        key = f'<key tag 0x{t2:x}>'
                    t3, d3, p3 = self._pair()
                    obj[key] = self._value(t3, d3, p3)
                return obj
            if tag == sc._SC_BACK_REFERENCE:
                return self.objects[data] if data < len(self.objects) \
                    else f'<backref {data}>'
            if tag == sc._SC_MAP_OBJECT:
                m = {}
                self.objects.append(m)
                while True:
                    t2, d2, p2 = self._pair()
                    if t2 == sc._SC_END_OF_KEYS:
                        break
                    k = self._value(t2, d2, p2)
                    t3, d3, p3 = self._pair()
                    # Keys stay typed, as Chrome's reader keeps them, so the number 1
                    # and the string "1" are two entries, as they are in the Map, and
                    # the renderer can write both (#444). Only numbers, strings and
                    # null are keyed by value. Any other key is held by identity:
                    # objects because a Map holds them that way (two equal Dates are
                    # two keys), and booleans, BigInts and undefined because Python
                    # would merge them with a number or a marker string (True == 1).
                    if not (t2 < sc._SC_HEADER or
                            t2 in (sc._SC_INT32, sc._SC_STRING, sc._SC_NULL)):
                        k = utils.ObjectMapKey(k)
                    m[k] = self._value(t3, d3, p3)
                return m
            if tag == sc._SC_SET_OBJECT:
                s = []
                self.objects.append(s)
                while True:
                    t2, d2, p2 = self._pair()
                    if t2 == sc._SC_END_OF_KEYS:
                        break
                    s.append(self._value(t2, d2, p2))
                return s
            if tag == sc._SC_STRING_OBJECT:
                return self._string(data)
            if tag == sc._SC_BOOLEAN_OBJECT:
                return bool(data)
            if tag == sc._SC_NUMBER_OBJECT:
                return struct.unpack('<d', self._bytes(8))[0]
            if tag in (sc._SC_BIGINT, sc._SC_BIGINT_OBJECT):
                sign = (data & 0x80000000) != 0
                n_digits = data & 0x7FFFFFFF
                raw = self._bytes(n_digits * 8)
                v = 0
                for i in range(n_digits):
                    v |= struct.unpack_from('<Q', raw, i * 8)[0] << (64 * i)
                return -v if sign else v
            if tag == sc._SC_ARRAY_BUFFER:
                n = data
                self._bytes(n)
                self._align8()
                return f'<ArrayBuffer: {n} bytes>'
            if tag == sc._SC_ARRAY_BUFFER_V2:
                n = struct.unpack('<Q', self._bytes(8))[0]
                self._bytes(n)
                self._align8()
                return f'<ArrayBuffer (v2): {n} bytes>'
            if tag == sc._SC_TYPED_ARRAY:
                scalar = data
                t2, d2, _ = self._pair()
                length = struct.unpack('<i', struct.pack('<I', d2))[0] \
                    if t2 == sc._SC_INT32 else d2
                self._pair()
                t4, d4, p4 = self._pair()
                self._value(t4, d4, p4)
                return f'<TypedArray[scalar={scalar}]: {length} elements>'
            if tag == sc._SC_TYPED_ARRAY_V2:
                scalar = data
                n = struct.unpack('<Q', self._bytes(8))[0]
                self._bytes(n)
                self._align8()
                return f'<TypedArray (v2)[scalar={scalar}]: {n} bytes>'
            if tag == sc._SC_DATA_VIEW:
                self._pair()
                self._pair()
                t4, d4, p4 = self._pair()
                self._value(t4, d4, p4)
                return '<DataView>'
            if tag == sc._SC_DATA_VIEW_V2:
                n = struct.unpack('<Q', self._bytes(8))[0]
                self._bytes(n)
                self._align8()
                return '<DataView (v2)>'
            if sc._SC_TYPED_ARRAY_V1_MIN <= tag <= sc._SC_TYPED_ARRAY_V1_MAX:
                length = data
                t2, d2, p2 = self._pair()
                self._value(t2, d2, p2)
                return f'<TypedArray (v1): {length} elements>'
            if tag == sc._SC_REGEXP_OBJECT:
                flags = data
                t2, d2, _ = self._pair()
                src = self._string(d2) if t2 == sc._SC_STRING else '<not string>'
                return f'/{src}/<flags={flags}>'
            if tag == sc._SC_ERROR_OBJECT:
                return '<Error>'
            return f'<unknown SCTAG 0x{tag:08x}>'

    # IDB key type prefixes from mozilla-central/dom/indexedDB/Key.cpp.
    _IDB_KEY_FLOAT = 0x10
    _IDB_KEY_DATE = 0x20
    _IDB_KEY_STRING = 0x30
    _IDB_KEY_BINARY = 0x40
    _IDB_KEY_ARRAY = 0x50
    _IDB_KEY_TERMINATOR = 0x00

    @classmethod
    def _decode_idb_key(cls, raw):
        # IDB key encoding: one-byte type prefix + sortable encoding.
        # We aim for a recognizable string, not perfect round-tripping.
        if not raw:
            return ''
        raw = bytes(raw)

        def _decode_one(buf, pos):
            if pos >= len(buf):
                return '', pos
            t = buf[pos]
            pos += 1
            if t == cls._IDB_KEY_STRING:
                chars = []
                while pos < len(buf):
                    b = buf[pos]
                    if b == 0:
                        pos += 1
                        break
                    if b <= 0x7F:
                        chars.append(chr(b - 1))
                        pos += 1
                    elif b <= 0xBF and pos + 1 < len(buf):
                        c = ((b & 0x3F) << 8) | buf[pos + 1]
                        chars.append(chr(c + 0x7F))
                        pos += 2
                    elif pos + 2 < len(buf):
                        # Three bytes hold the code unit itself, shifted left by 6 under
                        # the 0xC0 marker, with no adjustment (Key::EncodeAsString).
                        c = ((b & 0x3F) << 10) | (buf[pos + 1] << 2) | (buf[pos + 2] >> 6)
                        chars.append(chr(c))
                        pos += 3
                    else:
                        pos += 1
                # The decoded values are UTF-16 code units: join surrogate pairs into
                # one character and show an unpaired surrogate as U+FFFD.
                text = ''.join(chars).encode('utf-16-le', 'surrogatepass')
                return text.decode('utf-16-le', errors='replace'), pos
            if t == cls._IDB_KEY_FLOAT or t == cls._IDB_KEY_DATE:
                if pos + 8 > len(buf):
                    return f'<truncated {t:02x}>', len(buf)
                # Big-endian with sign-bit flipped so negatives sort before positives; undo.
                raw8 = bytearray(buf[pos:pos + 8])
                pos += 8
                if raw8[0] & 0x80:
                    raw8[0] &= 0x7F
                else:
                    for i in range(8):
                        raw8[i] ^= 0xFF
                d = struct.unpack('>d', bytes(raw8))[0]
                if t == cls._IDB_KEY_DATE:
                    return f'<Date: {d} ms>', pos
                return repr(d), pos
            if t == cls._IDB_KEY_BINARY:
                end = buf.find(b'\x00', pos)
                if end == -1:
                    end = len(buf)
                chunk = buf[pos:end]
                return f'<binary: {chunk.hex()}>', end + 1
            if t == cls._IDB_KEY_ARRAY:
                items = []
                while pos < len(buf) and buf[pos] != cls._IDB_KEY_TERMINATOR:
                    item, pos = _decode_one(buf, pos)
                    items.append(item)
                if pos < len(buf):
                    pos += 1
                return '[' + ', '.join(items) + ']', pos
            return f'<unknown idb key type 0x{t:02x}: {buf[pos:].hex()}>', len(buf)

        try:
            value, _ = _decode_one(raw, 0)
            return value
        except Exception:
            return raw.hex()

    def get_indexeddb(self, path):
        storage_root = os.path.join(path, 'storage', 'default')
        log.info(f'IndexedDB from {storage_root}:')
        if not os.path.isdir(storage_root):
            log.info(' - storage/default not present')
            return 0

        results = []
        unparsed = ParseFailures('IndexedDB')
        idb_files_seen = 0
        idb_files_with_data = 0
        decode_failures = 0
        empty_blobs = 0

        for origin_folder in sorted(os.listdir(storage_root)):
            idb_dir = os.path.join(storage_root, origin_folder, 'idb')
            if not os.path.isdir(idb_dir):
                continue
            for db_filename in sorted(os.listdir(idb_dir)):
                if not db_filename.endswith('.sqlite'):
                    continue
                idb_files_seen += 1

                conn = utils.open_sqlite_db(self, idb_dir, db_filename)
                if not conn:
                    unparsed.source(db_filename, self.describe_open_failure())
                    continue

                try:
                    cursor = conn.cursor()

                    origin = self._decode_origin_folder(origin_folder)
                    db_name = db_filename[:-len('.sqlite')]
                    try:
                        cursor.execute(
                            'SELECT origin, name FROM database LIMIT 1')
                        row = cursor.fetchone()
                        if row:
                            origin = row.get('origin') or origin
                            db_name = row.get('name') or db_name
                    except Exception:
                        pass

                    store_names = {}
                    try:
                        cursor.execute(
                            'SELECT id, name FROM object_store')
                        for r in cursor:
                            store_names[r.get('id')] = r.get('name') or ''
                    except Exception:
                        pass

                    try:
                        cursor.execute(
                            'SELECT object_store_id, key, data FROM object_data')
                    except Exception as e:
                        unparsed.source(db_filename, f'object_data unreadable ({e})')
                        continue

                    # Absolute, like every other record's source_path; the profile-relative form
                    # is each writer's source_item (see analysis.profile_relative_path).
                    source_path = os.path.join(idb_dir, db_filename)
                    seq = 0
                    got_any = False
                    for row in cursor:
                        seq += 1
                        store_id = row.get('object_store_id')
                        store_name = store_names.get(store_id, f'store_{store_id}')
                        key_blob = row.get('key')
                        data_blob = row.get('data')

                        key_str = self._decode_idb_key(key_blob) if key_blob else ''

                        # The deserialized value is kept and rendered at output time, so
                        # plugins get the structure rather than a re-parse of its text.
                        # value_str is only set when there is no object to keep.
                        value_str = None
                        value_obj = Firefox.IndexedDBItem._NO_VALUE_OBJ
                        if data_blob:
                            try:
                                decompressed = self._snappy_decompress(bytes(data_blob))
                                reader = Firefox._StructuredCloneReader(self, decompressed)
                                value_obj = reader.read()
                            except Exception as e:
                                decode_failures += 1
                                unparsed.record(f'{db_filename}:{key_str}',
                                              f'value decode failed ({e})')
                                value_str = f'<decode failed: {e}>'
                        else:
                            empty_blobs += 1

                        item = Firefox.IndexedDBItem(
                            profile=self.profile_path,
                            origin=origin,
                            key=key_str,
                            value=value_str,
                            seq=seq,
                            state='Live',
                            database=db_name,
                            object_store=store_name,
                            source_path=source_path,
                            value_obj=value_obj,
                        )
                        results.append(item)
                        got_any = True
                    if got_any:
                        idb_files_with_data += 1
                finally:
                    conn.close()

        log.info(
            f' - Parsed {len(results)} records from {idb_files_with_data} '
            f'IndexedDB files ({idb_files_seen} scanned, '
            f'{decode_failures} decode failures, {empty_blobs} empty blobs)'
        )
        self.parsed_storage.extend(results)
        return unparsed.result(len(results))

    def get_cache_storage(self, path):
        # Cache API (JS-visible, used by Service Workers) is distinct from cache2.
        # Each origin has cache/caches.sqlite + a morgue/<bucket>/<uuid>.final tree;
        # bucket is the last two hex chars of the body UUID parsed as decimal.
        storage_root = os.path.join(path, 'storage', 'default')
        log.info(f'Cache API storage from {storage_root}:')
        if not os.path.isdir(storage_root):
            log.info(' - storage/default not present')
            return 0

        # Queries for different versions. Each origin's database is migrated only when the
        # origin next uses it, so one profile can need more than one of these, and the
        # profile's version doesn't say which: each database is tried newest query first.
        queries = {
            # caches schema 29 added response_body_disk_size.
            122: ('SELECT id, cache_id, request_method, '
                  '       request_url_no_query, request_url_query, '
                  '       request_referrer, response_status, '
                  '       response_status_text, response_body_id, '
                  '       response_body_disk_size '
                  'FROM entries'),
            1: ('SELECT id, cache_id, request_method, '
                '       request_url_no_query, request_url_query, '
                '       request_referrer, response_status, '
                '       response_status_text, response_body_id '
                'FROM entries'),
        }

        results = []
        unparsed = ParseFailures('Cache API')
        origins_seen = 0
        origins_with_data = 0
        missing_bodies = 0

        for origin_folder in sorted(os.listdir(storage_root)):
            cache_dir = os.path.join(storage_root, origin_folder, 'cache')
            db_file = os.path.join(cache_dir, 'caches.sqlite')
            if not os.path.isfile(db_file):
                continue
            origins_seen += 1
            morgue_dir = os.path.join(cache_dir, 'morgue')

            conn = utils.open_sqlite_db(self, cache_dir, 'caches.sqlite')
            if not conn:
                unparsed.source(f'{origin_folder}/cache/caches.sqlite',
                              self.describe_open_failure())
                continue

            try:
                cursor = conn.cursor()

                origin = self._decode_origin_folder(origin_folder)

                # Cache names are UTF-16-LE BLOBs in storage.key.
                cache_names = {}
                try:
                    cursor.execute(
                        'SELECT cache_id, key FROM storage')
                    for row in cursor:
                        cid = row.get('cache_id')
                        key_bytes = row.get('key')
                        if key_bytes is None:
                            continue
                        try:
                            cache_names[cid] = bytes(key_bytes).decode(
                                'utf-16-le', errors='replace')
                        except Exception:
                            cache_names[cid] = f'<cache {cid}>'
                except Exception:
                    pass

                headers_by_entry = {}
                # Whether the whole table was read: only then does an entry with no
                # rows in it have no headers, rather than headers that were not read.
                # Rows read before a failure are used either way.
                headers_read = False
                try:
                    cursor.execute(
                        'SELECT entry_id, name, value FROM response_headers')
                    for row in cursor:
                        eid = row.get('entry_id')
                        headers_by_entry.setdefault(eid, []).append(
                            (row.get('name'), row.get('value')))
                    headers_read = True
                except Exception:
                    pass

                try:
                    self._execute_versioned_query(
                        cursor, queries, 'Cache API', version=max(queries))
                except Exception as e:
                    unparsed.source(f'{origin_folder}/cache/caches.sqlite',
                                  f'entries unreadable ({e})')
                    continue

                source_item = utils.relpath(db_file, self.profile_path)
                got_any = False
                file_mtime = None
                try:
                    file_mtime = os.path.getmtime(db_file)
                except OSError:
                    pass

                for row in cursor:
                    eid = row.get('id')
                    cid = row.get('cache_id')
                    cache_name = cache_names.get(cid, f'cache_{cid}')

                    base_url = row.get('request_url_no_query') or ''
                    query = row.get('request_url_query') or ''
                    url = base_url + query

                    body_id = row.get('response_body_id') or ''
                    # None when no size was recorded: before Firefox 122, or an entry stored
                    # before the column was added.
                    body_size = row.get('response_body_disk_size')
                    body_path = ''
                    if body_id:
                        stripped = body_id.strip('{}')
                        if len(stripped) >= 2:
                            try:
                                bucket = int(stripped[-2:], 16)
                                cand = os.path.join(
                                    morgue_dir, str(bucket), f'{body_id}.final')
                                if os.path.isfile(cand):
                                    body_path = utils.relpath(
                                        cand, self.profile_path)
                                else:
                                    missing_bodies += 1
                            except ValueError:
                                pass

                    # Rows read before a failure are kept. headers_read only decides
                    # what an entry with no rows has: none ([]) when the whole table
                    # was read, unread (None) when it was not.
                    header_pairs = headers_by_entry.get(eid)
                    if header_pairs is None and headers_read:
                        header_pairs = []
                    headers = dict(header_pairs or [])
                    content_type = headers.get('content-type', '')
                    etag = headers.get('etag', '') or ''
                    last_modified = headers.get('last-modified', '') or ''

                    if content_type and body_size:
                        data_summary = f'{content_type} ({body_size} bytes)'
                    elif content_type:
                        data_summary = content_type
                    elif body_size:
                        data_summary = f'{body_size} bytes'
                    elif body_id and body_size is None:
                        # There is a body, of unknown size.
                        data_summary = ''
                    else:
                        data_summary = '<no body>'

                    location_parts = [f'cache: {cache_name}']
                    if body_path:
                        location_parts.append(f'body: {body_path}')
                    elif body_id:
                        location_parts.append(f'body_id: {body_id} (file missing)')
                    locations = '; '.join(location_parts)

                    interp_parts = []
                    status = row.get('response_status')
                    status_text = row.get('response_status_text') or ''
                    method = row.get('request_method') or 'GET'
                    interp_parts.append(f'{method} -> {status} {status_text}'.strip())
                    referrer = row.get('request_referrer') or ''
                    if referrer:
                        interp_parts.append(f'Referrer: {referrer}')
                    interpretation = '; '.join(interp_parts)

                    if file_mtime:
                        request_time = datetime.datetime.fromtimestamp(
                            file_mtime, datetime.timezone.utc)
                        if self.timezone:
                            request_time = request_time.astimezone(self.timezone)
                    else:
                        request_time = datetime.datetime.fromtimestamp(
                            0, datetime.timezone.utc)

                    item = Firefox.CacheItem(
                        profile=self.profile_path,
                        url=url,
                        title=None,
                        request_time=request_time,
                        locations=locations,
                        # The Cache API keys an entry by its request URL, as Chrome's
                        # does; the body id is in `locations`, in the body file's path.
                        cache_key=url,
                    )
                    item.row_type = 'cache (Cache API)'
                    item.data_summary = data_summary
                    item.http_status = f'{status} {status_text}'.strip() \
                        if status is not None else None
                    item.http_headers_str = utils.format_http_headers(header_pairs)
                    item.etag = etag
                    item.last_modified = last_modified
                    item.interpretation = interpretation
                    item.source_item = source_item
                    results.append(item)
                    got_any = True

                if got_any:
                    origins_with_data += 1
            finally:
                conn.close()

        log.info(
            f' - Parsed {len(results)} entries from {origins_with_data} '
            f'origins ({origins_seen} scanned, {missing_bodies} bodies '
            f'missing from morgue)'
        )
        self.parsed_artifacts.extend(results)
        return unparsed.result(len(results))

    def parse_profile(self):
        try:
            input_listing = os.listdir(self.profile_path)
        except OSError as e:
            log.error(f'Unable to read Firefox profile {self.profile_path}: {e}')
            return

        # Detect the version up front so the live display's profile panel is correct from
        # the first frame.
        self.determine_version(self.profile_path)

        # Firefox declares its own group labels; the shared driver (lifted to
        # WebBrowser) owns only the presentation. File-presence gating stays here.
        group_order = [
            "User Activity",
            "Website Storage",
            "Browser Extensions",
            "Configuration & Supporting Data",
        ]

        with self.processing_display(group_order) as driver:
            # User Activity
            driver.group("User Activity")
            if 'places.sqlite' in input_listing:
                driver.run(
                    'URL records', 'places.sqlite', self.get_history,
                    self.profile_path, 'places.sqlite',
                    display_value='URL records',
                    artifact='history')

                driver.run(
                    'Download records', 'places.sqlite_downloads', self.get_downloads,
                    self.profile_path, 'places.sqlite',
                    display_value='Download records',
                    artifact='downloads')

                driver.run(
                    'Bookmark records', 'Bookmarks', self.get_bookmarks,
                    self.profile_path, 'places.sqlite',
                    display_value='Bookmark records',
                    artifact='bookmarks')

            if 'formhistory.sqlite' in input_listing:
                driver.run(
                    'Form history records', 'formhistory.sqlite', self.get_form_history,
                    self.profile_path, 'formhistory.sqlite',
                    display_value='Form history records',
                    artifact='autofill')

            if 'sessionstore.jsonlz4' in input_listing or 'sessionstore-backups' in input_listing:
                driver.run(
                    'Session (tab) records', 'Sessions', self.get_sessionstore,
                    self.profile_path,
                    reads=[os.path.join(self.profile_path, 'sessionstore.jsonlz4'),
                           os.path.join(self.profile_path, 'sessionstore-backups')],
                    display_value='Session (tab) records',
                    artifact='sessions')

            if 'bookmarkbackups' in input_listing:
                driver.run(
                    'Bookmark backup records', 'Bookmark Backups', self.get_bookmark_backups,
                    self.profile_path,
                    reads=[os.path.join(self.profile_path, 'bookmarkbackups')],
                    display_value='Bookmark backup records',
                    artifact='bookmark-backups')

            if 'favicons.sqlite' in input_listing:
                driver.run(
                    'Favicon-derived URL records', 'Favicons', self.get_favicons,
                    self.profile_path, 'favicons.sqlite',
                    display_value='Favicon-derived URL records',
                    artifact='favicons')

            # Website Storage
            driver.group("Website Storage")
            if 'cookies.sqlite' in input_listing:
                driver.run(
                    'Cookie records', 'Cookies', self.get_cookies,
                    self.profile_path, 'cookies.sqlite',
                    display_value='Cookie records',
                    artifact='cookies')

            # A link that leads out of the evidence may lead nowhere on this computer, so it
            # is looked for as well as the directory, for the artifacts to be reported.
            storage_path = os.path.join(self.profile_path, 'storage', 'default')
            if os.path.isdir(storage_path) or utils.outside_link(storage_path, self.evidence_roots):
                driver.run(
                    'Local Storage records', 'Local Storage', self.get_local_storage,
                    self.profile_path, reads=self._storage_folders(storage_path, 'ls'),
                    display_value='Local Storage records',
                    artifact='local-storage')

                driver.run(
                    'IndexedDB records', 'IndexedDB', self.get_indexeddb,
                    self.profile_path, reads=self._storage_folders(storage_path, 'idb'),
                    display_value='IndexedDB records',
                    artifact='indexeddb')

                driver.run(
                    'Cache API records', 'Cache API', self.get_cache_storage,
                    self.profile_path, reads=self._storage_folders(storage_path, 'cache'),
                    display_value='Cache API records',
                    artifact='cache-api')

            cache_dir = self._resolve_cache_dir()
            own_cache = os.path.join(self.profile_path, 'cache2', 'entries')
            if not cache_dir and utils.outside_link(own_cache, self.evidence_roots):
                cache_dir = own_cache
            if cache_dir:
                driver.run(
                    'Cache records', 'Cache', self.get_cache,
                    cache_dir,
                    display_value='Cache records',
                    artifact='cache')
            else:
                log.info('No Firefox cache2 directory found; skipping cache parse.')

            # Browser Extensions
            driver.group("Browser Extensions")
            if 'extensions.json' in input_listing:
                driver.run(
                    'Installed Extensions', 'Extensions', self.get_extensions,
                    self.profile_path, 'extensions.json',
                    display_value='Installed Extensions',
                    artifact='extensions')

            # Configuration & Supporting Data
            driver.group("Configuration & Supporting Data")
            if 'prefs.js' in input_listing:
                driver.run(
                    'Preference items', 'Preferences', self.get_preferences,
                    self.profile_path, 'prefs.js',
                    display_value='Preference items',
                    artifact='preferences')

            if 'permissions.sqlite' in input_listing:
                driver.run(
                    'Permission records', 'Permissions', self.get_permissions,
                    self.profile_path, 'permissions.sqlite',
                    display_value='Permission records',
                    artifact='permissions')

            if 'SiteSecurityServiceState.bin' in input_listing:
                driver.run(
                    'HSTS records', 'HSTS', self.get_hsts,
                    self.profile_path, 'SiteSecurityServiceState.bin',
                    display_value='HSTS records',
                    artifact='hsts')

            if 'logins.json' in input_listing:
                driver.run(
                    'Saved login records', 'Logins', self.get_logins,
                    self.profile_path, 'logins.json',
                    display_value='Saved login records',
                    artifact='logins')

            if 'bounce-tracking-protection.sqlite' in input_listing:
                driver.run(
                    'Bounce-tracking records', 'Bounce Tracking', self.get_bounce_tracking,
                    self.profile_path, 'bounce-tracking-protection.sqlite',
                    display_value='Bounce-tracking records',
                    artifact='bounce-tracking')

            if 'protections.sqlite' in input_listing:
                driver.run(
                    'Content-blocking event records', 'Content Blocking', self.get_content_blocking,
                    self.profile_path, 'protections.sqlite',
                    display_value='Content-blocking event records',
                    artifact='content-blocking')

        self.parsed_artifacts.sort(key=timeline_sort_key)

    class URLItem(WebBrowser.URLItem):
        browser_family = 'Firefox'

    class BookmarkItem(WebBrowser.BookmarkItem):
        browser_family = 'Firefox'

    class BookmarkFolderItem(WebBrowser.BookmarkFolderItem):
        browser_family = 'Firefox'

    class CookieItem(WebBrowser.CookieItem):
        browser_family = 'Firefox'

    class DownloadItem(WebBrowser.DownloadItem):
        browser_family = 'Firefox'

    class AutofillItem(WebBrowser.AutofillItem):
        browser_family = 'Firefox'

    class CacheItem(WebBrowser.CacheItem):
        browser_family = 'Firefox'

    class SiteSetting(WebBrowser.SiteSetting):
        browser_family = 'Firefox'

    class LoginItem(WebBrowser.LoginItem):
        browser_family = 'Firefox'

    class BrowserExtension(WebBrowser.BrowserExtension):
        browser_family = 'Firefox'

        # Only extensions.json is read. Nothing below is looked for, in the XPI or
        # anywhere else in the profile.
        not_parsed = ('content scripts', 'dynamic scripts', 'granted and withheld permissions',
                      'DNR rules', 'extension storage')

        # Fields the base class starts as empty lists or False, for Chrome to fill.
        # Nothing fills them here, and an empty list in a record says the add-on has
        # none. None says nothing, and the JSONL encoder leaves None out.
        _UNREAD_FIELDS = (
            'content_scripts', 'dynamic_scripts', 'historical_dynamic_scripts',
            'granted_api', 'withholding_api', 'runtime_granted_api',
            'granted_scriptable_host', 'withholding_scriptable_host',
            'runtime_granted_scriptable_host',
            'granted_explicit_host', 'withholding_explicit_host',
            'runtime_granted_explicit_host',
            # Chrome's places an extension can be found. None of them exists in Firefox.
            'on_disk', 'in_secure_prefs', 'in_preferences')

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            for field in self._UNREAD_FIELDS:
                setattr(self, field, None)

        @property
        def source(self):
            # The base class reports Chrome's disk / Secure Preferences presence.
            return 'extensions.json'

    class SessionItem(WebBrowser.SessionItem):
        browser_family = 'Firefox'

    class LocalStorageItem(WebBrowser.LocalStorageItem):
        browser_family = 'Firefox'

    class IndexedDBItem(WebBrowser.IndexedDBItem):
        browser_family = 'Firefox'
