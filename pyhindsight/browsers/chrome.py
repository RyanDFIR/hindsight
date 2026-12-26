# -*- coding: utf-8 -*-
import collections
import copy
import hashlib
import hmac
from contextlib import contextmanager
import math
import os
import pathlib
import sqlite3
import struct
import sys
import time
import datetime
import re
import json
import logging
import puremagic
import base64
from pyhindsight.lib import ccl_chromium_reader
from pyhindsight.lib.ccl_vendored import CCL_CHROMIUM_READER_COMMIT

from pyhindsight.browsers import chromium_schema_versions
from pyhindsight.browsers.webbrowser import (
    ParseFailures, ParseResult, WebBrowser, timeline_sort_key, utc_instant, versions_for_schema)
from pyhindsight import chrome_enums, utils
from pyhindsight import content_encoding as body_decoder

# Try to import optional modules - do nothing on failure, as status is tracked elsewhere
try:
    import win32crypt
except ImportError:
    pass

try:
    import keyring
except ImportError:
    pass

try:
    from Cryptodome.Cipher import AES
    from Cryptodome.Protocol.KDF import PBKDF2
except ImportError:
    pass

log = logging.getLogger(__name__)

# Chrome's secondary cache directories, as (directory, row_type, artifact selector).
# The three Dawn caches share one 'dawn-cache' selector: they are the same class of GPU
# artifact and are wanted (or unwanted) together. Module level so the selectors can be
# checked against the artifact catalog by tests.
SECONDARY_CACHE_DIRS = [
    ('GPUCache', 'gpu', 'gpu-cache'),
    ('Media Cache', 'media', 'media-cache'),
    ('DawnCache', 'dawn', 'dawn-cache'),
    ('DawnWebGPUCache', 'dawn webgpu', 'dawn-cache'),
    ('DawnGraphiteCache', 'dawn graphite', 'dawn-cache'),
]

# The Site Characteristics LevelDB carries a `database_metadata` record whose value is
# the store's bare schema version. This is the one this parser's SiteDataProto was built
# against; anything else is parsed anyway but reported, since a schema change is exactly
# what would make the output quietly wrong.
SITE_CHARACTERISTICS_SCHEMA_VERSION = b'1'

# Most records kept from one IndexedDB store directory. The limit exists for the XLSX
# output: a worksheet holds at most 1,048,576 rows, xlsxwriter silently discards writes
# past that, and every IndexedDB record lands on the one Storage sheet. This replaces a
# skip hard-coded to one extension's store, which covered exactly that store and nothing
# else. A store over the cap keeps its first records; the rest are still read, so they
# can be counted, and reported as unparsed records rather than silently missing. It is
# per store, so it keeps any one store well clear of the sheet limit but does not bound
# the sheet's total.
INDEXEDDB_MAX_RECORDS_PER_STORE = 500_000


def chrome_versions_for_schema(database, schema_version, schema_versions=None):
    """The Chrome versions that leave 'database' with 'schema_version' in its meta table.

    See versions_for_schema, which says what it does with a version it can't match.

    The data starts at Chrome 3, where Chromium's release tags do, so a version the oldest
    release writes also maps to Chrome 1 and 2, which may have written it too.
    """
    if schema_versions is None:
        schema_versions = chromium_schema_versions.SCHEMA_VERSIONS
    matches = versions_for_schema(database, schema_version, schema_versions, 'Chrome')
    if matches and schema_versions:
        oldest = min(schema_versions)
        if matches[0] == oldest:
            matches = list(range(1, oldest)) + matches
    return matches


def cache_row_type(row_type, was_recovered):
    """'cache' -> 'cache (recovered)' and 'cache (gpu)' -> 'cache (gpu, recovered)', for an
    entry the cache's index no longer leads to. Others keep their type."""
    if not was_recovered:
        return row_type
    row_type = row_type or 'cache'
    return f'{row_type[:-1]}, recovered)' if row_type.endswith(')') else f'{row_type} (recovered)'


def iterate_cache_entries(profile, decompress=True):
    """Yield (key, entry, error) for a Chromium cache, one cache key at a time.

    `decompress` is passed to ccl as `iterate_cache`'s is: with it False, each body is
    left as it was sent, for a caller that decompresses it itself.

    ccl's `iterate_cache` is a single generator over the whole cache, and an entry is
    decoded inside it: a corrupt date, a short metadata buffer or a truncated data stream
    raises there and ends the generator, so one bad entry decided how much of the cache
    directory was read. Walking the keys and reading each through the per-key helper
    `iterate_cache` itself uses turns that into one failed key, yielded with its error.

    The helper is private to ccl_chromium_reader, but the copy bundled under
    pyhindsight/lib only changes when tools/vendor_ccl.py is run, and
    tests/test_cache_entry_isolation.py checks the helpers are still there with the
    arguments used here.

    The cache is closed when the walk ends, however it ends. A blockfile cache keeps its
    data_N files open once it has read them, and the bundled ccl's
    ChromiumProfileFolder.close() does not close the cache, so without this the files
    stay open (and on Windows cannot be deleted) until the folder is garbage collected.
    """
    profile._lazy_load_cache()
    cache = getattr(profile, '_cache', None)
    if cache is None:
        return
    try:
        for key in cache.cache_keys():
            try:
                entries = list(profile._yield_cache_record(key, decompress, False))
            except Exception as e:
                yield key, None, e
                continue
            for entry in entries:
                yield key, entry, None
    finally:
        cache.close()


def log_unknown_download_codes(unknown_codes):
    """Log one line per download code Hindsight couldn't decode, with how many downloads had it.

    unknown_codes is the Counter of (kind, code) filled by the DownloadItem decode_* methods.
    """
    for (kind, code), count in unknown_codes.items():
        noun = 'download' if count == 1 else 'downloads'
        log.error(f' - Error decoding {kind} {code} for {count} {noun}')


class Chrome(WebBrowser):
    def __init__(self, profile_path, browser_name=None, cache_path=None, version=None, timezone=None,
                 storage=None, available_decrypts=None, no_copy=None, temp_dir=None,
                 originator_guids=None, artifact_filter=None):
        WebBrowser.__init__(
            self, profile_path, browser_name=browser_name, cache_path=cache_path, version=version, timezone=timezone,
            no_copy=no_copy, temp_dir=temp_dir, artifact_filter=artifact_filter)
        # Honor a variant passed by the caller (e.g. "Edge", "Brave", "Vivaldi");
        # all Chromium variants currently share this parser and differ only in variant.
        self.browser_name = browser_name or "Chrome"
        self.timezone = timezone
        self.installed_extensions = {}
        # Per-extension records keyed by ext_id, merged from the on-disk Extensions/
        # directory (get_extensions) and Secure Preferences or Preferences
        # (get_extension_settings).
        # Merge is order-independent; installed_extensions['data'] is rebuilt from this.
        self._extensions_by_id = {}
        self.cached_key = None
        self.available_decrypts = available_decrypts
        self.storage = storage
        self.no_copy = no_copy
        self.temp_dir = temp_dir
        self.hsts_hashes = {}
        self.kg_entities = {}
        # How many entity IDs this profile's lookup sent to Google, and how many of those
        # came back with a name, for the run summary.
        self.kg_ids_sent = 0
        self.kg_ids_resolved = 0
        self.originator_guids = originator_guids
        # Per-store IndexedDB record cap. An instance attribute rather than a bare
        # module read, so a caller with a known-good corpus can raise it (or set it to
        # None to disable the cap) without patching the module.
        self.indexeddb_max_records_per_store = INDEXEDDB_MAX_RECORDS_PER_STORE

        if self.originator_guids is None:
            self.originator_guids = {}

        if self.preferences is None:
            self.preferences = []

        if self.storage is None:
            self.storage = {}

        if self.structure is None:
            self.structure = {}

        if self.version is None:
            self.version = []

        if self.available_decrypts is None:
            self.available_decrypts = {'windows': 0, 'mac': 0, 'linux': 0}

        if self.available_decrypts['windows'] == 1:
            import win32crypt

        if self.available_decrypts['mac'] == 1:
            import keyring
            from Cryptodome.Cipher import AES
            from Cryptodome.Protocol.KDF import PBKDF2

        if self.available_decrypts['linux'] == 1:
            from Cryptodome.Cipher import AES
            from Cryptodome.Protocol.KDF import PBKDF2

    def determine_version(self):
        """Determine the version of Chrome databases files, from the schema version each one records in its
        meta table, or failing that by looking for combinations of columns in certain tables.
        The column checks are based on research I did to create "Chrome Evolution" tool - dfir.blog/chrome-evolution
        """

        possible_versions = list(range(1, max(chromium_schema_versions.RELEASE_TAGS) + 1))
        previous_possible_versions = possible_versions[:]

        def update_and_rollback_if_empty(version_list, prev_version_list):
            if len(version_list) == 0:
                version_list = prev_version_list[:]
                log.warning('Last version structure check eliminated all possible versions; skipping that file.')
            else:
                prev_version_list = version_list[:]
            return version_list, prev_version_list

        def trim_lesser_versions_if(column, table, version):
            """Remove version numbers < 'version' from 'possible_versions' if 'column' isn't in 'table', and keep
            versions >= 'version' if 'column' is in 'table'.
            """
            if table:
                if column in table:
                    possible_versions[:] = [x for x in possible_versions if x >= version]
                else:
                    possible_versions[:] = [x for x in possible_versions if x < version]

        def trim_greater_versions_if(column, table, version):
            """Remove version numbers > 'version' from 'possible_versions' if 'column' isn't in 'table', and keep
            versions =< 'version' if 'column' is in 'table'.
            """
            if table:
                if column in table:
                    possible_versions[:] = [x for x in possible_versions if x <= version]
                else:
                    possible_versions[:] = [x for x in possible_versions if x > version]

        def trim_versions_outside_if(column, table, added, removed):
            """For a column Chrome added in 'added' and dropped in 'removed': keep versions
            'added' <= x < 'removed' if 'column' is in 'table', and keep the versions outside
            that range if it isn't.
            """
            if table:
                if column in table:
                    possible_versions[:] = [x for x in possible_versions if added <= x < removed]
                else:
                    possible_versions[:] = [x for x in possible_versions if x < added or x >= removed]

        def trim_lesser_versions(version):
            """Remove version numbers < 'version' from 'possible_versions'"""
            possible_versions[:] = [x for x in possible_versions if x >= version]

        def narrow_to_schema_version(database):
            """Keep the Chrome versions that write 'database's meta.version. Returns False if the schema data
            can't place that version, so the caller runs its column checks instead.
            """
            schema_version = self.schema_versions.get(database)
            chrome_versions = chrome_versions_for_schema(database, schema_version)
            if chrome_versions is None:
                return False
            # INFO rather than DEBUG: it says which database set the detected version range.
            log.info(f' - {database} schema version {schema_version}: Chrome '
                     f'{chrome_versions[0]}-{chrome_versions[-1]}')
            possible_versions[:] = [x for x in possible_versions if x in chrome_versions]
            return True

        # A database's meta.version pins it to the Chrome versions that write that schema version (see
        # chromium_schema_versions). The column checks under each database only run when it can't: no meta
        # table, or a version the data doesn't cover.
        if 'History' in list(self.structure.keys()) and not narrow_to_schema_version('History'):
            log.debug('Analyzing \'History\' structure')
            log.debug(f' - Starting possible versions:  {possible_versions}')
            if 'visits' in list(self.structure['History'].keys()):
                trim_lesser_versions_if('visit_duration', self.structure['History']['visits'], 20)
                trim_lesser_versions_if('incremented_omnibox_typed_score', self.structure['History']['visits'], 68)
                trim_lesser_versions_if('originator_from_visit', self.structure['History']['visits'], 106)
                trim_lesser_versions_if('is_known_to_sync', self.structure['History']['visits'], 107)
                trim_lesser_versions_if('consider_for_ntp_most_visited', self.structure['History']['visits'], 114)
                trim_lesser_versions_if('external_referrer_url', self.structure['History']['visits'], 117)
                trim_lesser_versions_if('visited_link_id', self.structure['History']['visits'], 119)
                trim_lesser_versions_if('app_id', self.structure['History']['visits'], 122)
            if 'visit_source' in list(self.structure['History'].keys()):
                trim_lesser_versions_if('source', self.structure['History']['visit_source'], 7)
            if 'downloads' in list(self.structure['History'].keys()):
                trim_lesser_versions_if('target_path', self.structure['History']['downloads'], 26)
                trim_lesser_versions_if('opened', self.structure['History']['downloads'], 16)
                trim_lesser_versions_if('referrer', self.structure['History']['downloads'], 29)
                trim_lesser_versions_if('etag', self.structure['History']['downloads'], 30)
                trim_lesser_versions_if('original_mime_type', self.structure['History']['downloads'], 37)
                trim_lesser_versions_if('tab_url', self.structure['History']['downloads'], 51)
                trim_lesser_versions_if('last_access_time', self.structure['History']['downloads'], 59)
                trim_lesser_versions_if('by_web_app_id', self.structure['History']['downloads'], 115)
            if 'downloads_slices' in list(self.structure['History'].keys()):
                trim_lesser_versions(58)
            if 'content_annotations' in list(self.structure['History'].keys()):
                trim_lesser_versions(91)
                trim_lesser_versions_if('related_searches', self.structure['History']['content_annotations'], 94)
                trim_lesser_versions_if('visibility_score', self.structure['History']['content_annotations'], 95)
                trim_lesser_versions_if('search_terms', self.structure['History']['content_annotations'], 100)
                trim_lesser_versions_if('alternative_title', self.structure['History']['content_annotations'], 104)
            if 'context_annotations' in list(self.structure['History'].keys()):
                trim_lesser_versions(92)
                trim_lesser_versions_if(
                    'total_foreground_duration', self.structure['History']['context_annotations'], 96)
            if 'clusters' in list(self.structure['History'].keys()):
                trim_lesser_versions(93)
                trim_lesser_versions_if('originator_cluster_id', self.structure['History']['clusters'], 111)
            log.debug(f' - Finishing possible versions: {possible_versions}')

        possible_versions, previous_possible_versions = \
            update_and_rollback_if_empty(possible_versions, previous_possible_versions)

        if 'Cookies' in list(self.structure.keys()) and not narrow_to_schema_version('Cookies'):
            log.debug("Analyzing 'Cookies' structure")
            log.debug(f' - Starting possible versions:  {possible_versions}')
            if 'cookies' in list(self.structure['Cookies'].keys()):
                trim_lesser_versions_if('source_port', self.structure['Cookies']['cookies'], 88)
                trim_lesser_versions_if('source_scheme', self.structure['Cookies']['cookies'], 80)
                trim_lesser_versions_if('samesite', self.structure['Cookies']['cookies'], 76)
                trim_lesser_versions_if('is_persistent', self.structure['Cookies']['cookies'], 66)
                trim_lesser_versions_if('encrypted_value', self.structure['Cookies']['cookies'], 33)
                trim_lesser_versions_if('priority', self.structure['Cookies']['cookies'], 28)
                trim_lesser_versions_if('source_type', self.structure['Cookies']['cookies'], 125)
            log.debug(f' - Finishing possible versions: {possible_versions}')

        possible_versions, previous_possible_versions = \
            update_and_rollback_if_empty(possible_versions, previous_possible_versions)

        if 'DIPS' in list(self.structure.keys()) and not narrow_to_schema_version('DIPS'):
            log.debug("Analyzing 'DIPS' structure")
            log.debug(f' - Starting possible versions:  {possible_versions}')
            if 'bounces' in list(self.structure['DIPS'].keys()):
                trim_lesser_versions_if('first_bounce_time', self.structure['DIPS']['bounces'], 114)
                trim_lesser_versions_if('first_web_authn_assertion_time', self.structure['DIPS']['bounces'], 117)
                trim_lesser_versions_if('first_user_activation_time', self.structure['DIPS']['bounces'], 134)
                trim_greater_versions_if('first_site_storage_time', self.structure['DIPS']['bounces'], 141)
            log.debug(f' - Finishing possible versions: {possible_versions}')

        possible_versions, previous_possible_versions = \
            update_and_rollback_if_empty(possible_versions, previous_possible_versions)

        if 'Web Data' in list(self.structure.keys()) and not narrow_to_schema_version('Web Data'):
            log.debug("Analyzing 'Web Data' structure")
            log.debug(f' - Starting possible versions:  {possible_versions}')
            if 'autofill' in list(self.structure['Web Data'].keys()):
                trim_lesser_versions_if('name', self.structure['Web Data']['autofill'], 2)
                trim_lesser_versions_if('date_created', self.structure['Web Data']['autofill'], 35)
            if 'autofill_profiles' in list(self.structure['Web Data'].keys()):
                trim_lesser_versions_if('language_code', self.structure['Web Data']['autofill_profiles'], 36)
                # Chrome 100 rebuilt autofill_profiles without these two columns
                # (Web Data schema migration 100, MigrateToVersion100RemoveProfileValidityBitfieldColumn).
                trim_versions_outside_if('validity_bitfield', self.structure['Web Data']['autofill_profiles'], 63, 100)
                trim_versions_outside_if(
                    'is_client_validity_states_updated', self.structure['Web Data']['autofill_profiles'], 71, 100)
            if 'autofill_profile_addresses' in list(self.structure['Web Data'].keys()):
                trim_lesser_versions(86)
                trim_lesser_versions_if('city', self.structure['Web Data']['autofill_profile_addresses'], 87)
            if 'autofill_sync_metadata' in list(self.structure['Web Data'].keys()):
                trim_lesser_versions(57)
                trim_lesser_versions_if('model_type', self.structure['Web Data']['autofill_sync_metadata'], 69)
            if 'web_apps' not in list(self.structure['Web Data'].keys()):
                trim_lesser_versions(38)
            if 'credit_cards' in list(self.structure['Web Data'].keys()):
                trim_lesser_versions_if('billing_address_id', self.structure['Web Data']['credit_cards'], 53)
                trim_lesser_versions_if('nickname', self.structure['Web Data']['credit_cards'], 85)
            if 'masked_bank_accounts' in list(self.structure['Web Data'].keys()):
                trim_lesser_versions(123)
            if 'plus_addresses' in list(self.structure['Web Data'].keys()):
                trim_lesser_versions(124)
            if 'addresses' in list(self.structure['Web Data'].keys()):
                trim_lesser_versions(130)
            if 'attributes' in list(self.structure['Web Data'].keys()):
                trim_lesser_versions(134)
            log.debug(f' - Finishing possible versions: {possible_versions}')

        possible_versions, previous_possible_versions = \
            update_and_rollback_if_empty(possible_versions, previous_possible_versions)

        if 'Login Data' in list(self.structure.keys()) and not narrow_to_schema_version('Login Data'):
            log.debug("Analyzing 'Login Data' structure")
            log.debug(f' - Starting possible versions:  {possible_versions}')
            if 'logins' in list(self.structure['Login Data'].keys()):
                trim_lesser_versions_if('display_name', self.structure['Login Data']['logins'], 39)
                trim_lesser_versions_if('generation_upload_status', self.structure['Login Data']['logins'], 42)
                trim_greater_versions_if('ssl_valid', self.structure['Login Data']['logins'], 53)
                trim_lesser_versions_if('possible_username_pairs', self.structure['Login Data']['logins'], 59)
                trim_lesser_versions_if('id', self.structure['Login Data']['logins'], 73)
                trim_lesser_versions_if('moving_blocked_for', self.structure['Login Data']['logins'], 84)
            if 'field_info' in list(self.structure['Login Data'].keys()):
                trim_lesser_versions(80)
            if 'compromised_credentials' in list(self.structure['Login Data'].keys()):
                # Created in Chrome 80 (Login Data schema 26). Chrome 89 moved its rows to
                # insecure_credentials and dropped it.
                possible_versions[:] = [x for x in possible_versions if 80 <= x < 89]
            if 'insecure_credentials' in list(self.structure['Login Data'].keys()):
                trim_lesser_versions(89)
            log.debug(f' - Finishing possible versions: {possible_versions}')

        possible_versions, previous_possible_versions = \
            update_and_rollback_if_empty(possible_versions, previous_possible_versions)

        if 'Network Action Predictor' in list(self.structure.keys()):
            log.debug("Analyzing 'Network Action Predictor' structure")
            log.debug(f' - Starting possible versions:  {possible_versions}')
            if 'resource_prefetch_predictor_url' in list(self.structure['Network Action Predictor'].keys()):
                trim_lesser_versions(22)
                trim_lesser_versions_if(
                    'key', self.structure['Network Action Predictor']['resource_prefetch_predictor_url'], 55)
                trim_lesser_versions_if(
                    'proto', self.structure['Network Action Predictor']['resource_prefetch_predictor_url'], 54)
            if 'lcp_critical_path_predictor' in list(self.structure['Network Action Predictor'].keys()):
                trim_lesser_versions(117)
            if 'lcp_critical_path_predictor_initiator_origin' in list(self.structure['Network Action Predictor'].keys()):
                trim_lesser_versions(129)
            log.debug(f' - Finishing possible versions: {possible_versions}')

        possible_versions, previous_possible_versions = \
            update_and_rollback_if_empty(possible_versions, previous_possible_versions)

        self.version = possible_versions

    @staticmethod
    def _session_id_or_none(value):
        """Return a tab or window ID from History's context_annotations, or None if unset.

        Chrome writes -1 to tab_id and window_id when there was no valid SessionID, and -1
        is also the column default for rows written before the column existed.
        """
        return None if value == -1 else value

    @contextmanager
    def _execute_compatible_query(self, path, database, query, version, artifact_name):
        """Open *database*, find the highest compatible query version, execute it with schema fallback, yield cursor.

        Yields None (and logs) on any failure so callers can do ``if cursor is None: return``.
        The DB connection is always closed on exit.
        """

        compatible_version = version[0]
        while compatible_version not in query and compatible_version > 0:
            compatible_version -= 1

        if compatible_version == 0:
            log.warning(f' - No compatible query version found for {artifact_name}')
            yield None
            return

        log.info(f' - Using SQL query for {artifact_name} for Chrome v{compatible_version}')

        conn = utils.open_sqlite_db(self, path, database)
        if not conn:
            yield None
            return

        try:
            cursor = conn.cursor()
            # Try versions from highest compatible downward to handle schema gaps (e.g. missing columns in Guest Profiles)
            sorted_versions = sorted([v for v in query if v <= compatible_version], reverse=True)
            for attempt_version in sorted_versions:
                try:
                    cursor.execute(query[attempt_version])
                    if attempt_version != compatible_version:
                        log.info(f' - Fell back to SQL query for {artifact_name} for Chrome v{attempt_version}')
                    break
                except sqlite3.OperationalError as e:
                    log.warning(f' - Query for {artifact_name} v{attempt_version} failed ({e}); trying lower version')
            else:
                log.error(f' - No compatible query found for {artifact_name}; skipping')
                yield None
                return
            yield cursor
        finally:
            conn.close()

    def get_history(self, path, history_file, version, row_type):
        results = []

        log.info(f'History items from {history_file}')

        # Queries for different versions
        _cluster_subquery = (
            "(SELECT cav.visit_id, "
            "GROUP_CONCAT(CASE WHEN c.label IS NOT NULL AND c.label != '' "
            "THEN c.label || ' (' || cav.cluster_id || ')' "
            "ELSE CAST(cav.cluster_id AS TEXT) END, ', ') AS cluster_str "
            "FROM clusters_and_visits cav LEFT JOIN clusters c ON c.cluster_id = cav.cluster_id "
            "GROUP BY cav.visit_id) cav ON cav.visit_id = visits.id"
        )
        query = {107: f'''SELECT urls.id, urls.url, urls.title, urls.visit_count, urls.typed_count, urls.last_visit_time,
                            urls.hidden, visits.is_known_to_sync, visits.originator_cache_guid, visits.visit_time,
                            visits.from_visit, visits.opener_visit, visits.visit_duration, visits.transition,
                            visit_source.source, visits.id as visit_id, content_annotations.categories,
                            content_annotations.entities, context_annotations.response_code, context_annotations.tab_id,
                            context_annotations.window_id, cav.cluster_str
                        FROM urls
                                 JOIN visits ON urls.id = visits.url
                                 LEFT JOIN visit_source ON visits.id = visit_source.id
                                 LEFT JOIN content_annotations ON content_annotations.visit_id = visits.id
                                 LEFT JOIN context_annotations ON context_annotations.visit_id = visits.id
                                 LEFT JOIN {_cluster_subquery}
                      ''',
                 95: f'''SELECT urls.id, urls.url, urls.title, urls.visit_count, urls.typed_count, urls.last_visit_time,
                            urls.hidden, visits.visit_time, visits.from_visit, visits.opener_visit, visits.visit_duration,
                            visits.transition, visit_source.source, visits.id as visit_id, content_annotations.categories,
                            content_annotations.entities, cav.cluster_str
                        FROM urls
                                 JOIN visits ON urls.id = visits.url
                                 LEFT JOIN visit_source ON visits.id = visit_source.id
                                 LEFT JOIN content_annotations ON content_annotations.visit_id = visits.id
                                 LEFT JOIN {_cluster_subquery}
                     ''',
                 94: f'''SELECT urls.id, urls.url, urls.title, urls.visit_count, urls.typed_count, urls.last_visit_time,
                            urls.hidden, visits.visit_time, visits.from_visit, visits.opener_visit, visits.visit_duration,
                            visits.transition, visit_source.source, visits.id as visit_id, content_annotations.categories,
                            content_annotations.entities, cav.cluster_str
                        FROM urls
                                 JOIN visits ON urls.id = visits.url
                                 LEFT JOIN visit_source ON visits.id = visit_source.id
                                 LEFT JOIN content_annotations ON content_annotations.visit_id = visits.id
                                 LEFT JOIN {_cluster_subquery}
                     ''',
                 59: '''SELECT urls.id, urls.url, urls.title, urls.visit_count, urls.typed_count, urls.last_visit_time,
                            urls.hidden, visits.visit_time, visits.from_visit, visits.visit_duration,
                            visits.transition, visit_source.source, visits.id as visit_id
                        FROM urls JOIN visits
                        ON urls.id = visits.url LEFT JOIN visit_source ON visits.id = visit_source.id''',
                 30: '''SELECT urls.id, urls.url, urls.title, urls.visit_count, urls.typed_count, urls.last_visit_time,
                            urls.hidden, urls.favicon_id, visits.visit_time, visits.from_visit, visits.visit_duration,
                            visits.transition, visit_source.source, visits.id as visit_id
                        FROM urls JOIN visits 
                        ON urls.id = visits.url LEFT JOIN visit_source ON visits.id = visit_source.id''',
                 29: '''SELECT urls.id, urls.url, urls.title, urls.visit_count, urls.typed_count, urls.last_visit_time,
                            urls.hidden, urls.favicon_id, visits.visit_time, visits.from_visit, visits.visit_duration,
                            visits.transition, visit_source.source, visits.is_indexed, visits.id as visit_id
                        FROM urls JOIN visits 
                        ON urls.id = visits.url LEFT JOIN visit_source ON visits.id = visit_source.id''',
                 20: '''SELECT urls.id, urls.url, urls.title, urls.visit_count, urls.typed_count, urls.last_visit_time,
                            urls.hidden, urls.favicon_id, visits.visit_time, visits.from_visit, visits.visit_duration,
                            visits.transition, visit_source.source, visits.is_indexed, visits.id as visit_id
                        FROM urls JOIN visits 
                        ON urls.id = visits.url LEFT JOIN visit_source ON visits.id = visit_source.id''',
                 7:  '''SELECT urls.id, urls.url, urls.title, urls.visit_count, urls.typed_count, urls.last_visit_time,
                            urls.hidden, urls.favicon_id, visits.visit_time, visits.from_visit, visits.transition,
                            visit_source.source, visits.id as visit_id
                        FROM urls JOIN visits 
                        ON urls.id = visits.url LEFT JOIN visit_source ON visits.id = visit_source.id''',
                 1:  '''SELECT urls.id, urls.url, urls.title, urls.visit_count, urls.typed_count, urls.last_visit_time,
                            urls.hidden, urls.favicon_id, visits.visit_time, visits.from_visit, visits.transition,
                            visits.id as visit_id
                        FROM urls, visits WHERE urls.id = visits.url'''}

        source_item = utils.relpath(os.path.join(path, history_file), self.profile_path)
        with self._execute_compatible_query(path, history_file, query, version, 'History items') as cursor:
            if cursor is None:
                return None

            for row in cursor:
                duration = None
                # 0 is a stored value (also the column's default), so it is reported as
                # 0:00:00. Only a NULL or a schema without the column has no duration.
                if row.get('visit_duration') is not None:
                    duration = str(datetime.timedelta(microseconds=row.get('visit_duration')))

                new_row = Chrome.URLItem(
                    profile=self.profile_path,
                    visit_id=row.get('visit_id'),
                    url=row.get('url'),
                    title=row.get('title'),
                    visit_time=utils.to_datetime(row.get('visit_time'), self.timezone),
                    last_visit_time=utils.to_datetime(row.get('last_visit_time'), self.timezone),
                    visit_count=row.get('visit_count'),
                    typed_count=row.get('typed_count'),
                    from_visit=row.get('from_visit'),
                    transition=row.get('transition'),
                    hidden=row.get('hidden'),
                    favicon_id=row.get('favicon_id'),
                    indexed=row.get('is_indexed'),
                    visit_duration=duration,
                    visit_source=row.get('source'),
                    is_known_to_sync=row.get('is_known_to_sync'),
                    originator_cache_guid=row.get('originator_cache_guid'),
                    opener_visit=row.get('opener_visit'),
                    response_code=row.get('response_code'),
                    tab_id=self._session_id_or_none(row.get('tab_id')),
                    window_id=self._session_id_or_none(row.get('window_id')),
                    url_id=row.get('id'),
                )

                # The number itself, which is the key of the visit's sync metadata.
                new_row._stored_visit_time = row.get('visit_time')

                # Set the row type as determined earlier
                new_row.row_type = row_type

                # Parse content annotations
                categories = row.get('categories')
                new_row.category_ids = [c.strip() for c in categories.split(',') if c.strip()] if categories else None
                entities = row.get('entities')
                new_row.entity_ids = [e.strip() for e in entities.split(',') if e.strip()] if entities else None

                # Collect unique KG entity/category IDs for later resolution
                # IDs are stored as '/m/01mf0:99' (id:confidence); strip the score for API lookup
                if new_row.category_ids:
                    for cid in new_row.category_ids:
                        kg_id = cid.rsplit(':', 1)[0] if ':' in cid else cid
                        self.kg_entities.setdefault(kg_id, None)
                if new_row.entity_ids:
                    for eid in new_row.entity_ids:
                        kg_id = eid.rsplit(':', 1)[0] if ':' in eid else eid
                        self.kg_entities.setdefault(kg_id, None)

                new_row.cluster_str = row.get('cluster_str')

                # Translate the transition value to human-readable
                new_row.decode_transition(self.version)

                # Translate the numeric visit_source.source code to human-readable
                new_row.decode_source(self.browser_name, self.version)

                new_row.source_item = source_item
                results.append(new_row)

        self.parsed_artifacts.extend(results)
        return len(results)

    def get_media_history(self, path, history_file, version, row_type):
        results = []

        log.info(f'Media History items from {history_file}')

        # Queries for different versions
        query = {86: '''SELECT playback.url, playback.last_updated_time_s, playback.watch_time_s,
                            playback.has_video, playback.has_audio, playbackSession.title, 
                            playbackSession.source_title, playbackSession.duration_ms, playbackSession.position_ms
                        FROM playback LEFT JOIN playbackSession 
                            ON playback.last_updated_time_s = playbackSession.last_updated_time_s'''}

        def format_ms(ms):
            # H:MM:SS.mmm. Not str(timedelta)[:-3]: str() leaves the fraction off a whole
            # number of seconds, and cutting three characters then took the seconds.
            if ms is None:
                return None
            # base::TimeDelta::InMilliseconds() returns the int64 limits for an infinite
            # TimeDelta, and only for that. Media with no known end has an infinite duration.
            if ms == 2 ** 63 - 1:
                return 'infinite'
            if ms == -2 ** 63:
                return '-infinite'
            try:
                delta = datetime.timedelta(milliseconds=ms)
            except OverflowError:
                # Larger than any finite TimeDelta, so Chrome didn't write it. Show it as stored.
                return f'{ms} ms'
            except TypeError:
                # SQLite lets an INTEGER column hold text or a blob. Show what it holds.
                return repr(ms)
            whole = delta - datetime.timedelta(microseconds=delta.microseconds)
            return f'{whole}.{delta.microseconds // 1000:03d}'

        source_item = utils.relpath(os.path.join(path, history_file), self.profile_path)
        with self._execute_compatible_query(path, history_file, query, version, 'Media History items') as cursor:
            if cursor is None:
                return None

            for row in cursor:
                duration = format_ms(row.get('duration_ms'))
                position = format_ms(row.get('position_ms'))

                watch_time = None
                if row.get('watch_time_s') is not None:
                    try:
                        watch_time = f" {datetime.timedelta(seconds=row.get('watch_time_s'))}"
                    except OverflowError:
                        watch_time = f" {row.get('watch_time_s')} s"
                    except TypeError:
                        watch_time = f" {row.get('watch_time_s')!r}"

                row_title = ''
                if row.get('title'):
                    row_title = row.get('title')

                new_row = Chrome.MediaItem(
                    self.profile_path, row.get('url'), row_title,
                    utils.to_datetime(row.get('last_updated_time_s'), self.timezone), position,
                    duration, row.get('source_title'), watch_time, row.get('has_video'), row.get('has_audio'))

                new_row.row_type = row_type
                new_row.source_item = source_item
                results.append(new_row)

        self.parsed_artifacts.extend(results)
        return len(results)

    @staticmethod
    def _download_interpretation(item):
        """Build the Timeline Interpretation summary for a download from its richer fields
        (shared by the History and shared_proto_db download parsers)."""
        parts = []
        if getattr(item, 'download_source', None):
            parts.append(f'Source: {item.download_source}')
        by_ext = getattr(item, 'by_ext_name', None) or getattr(item, 'by_ext_id', None)
        if by_ext:
            parts.append(f'By extension: {by_ext}')
        if getattr(item, 'by_web_app_id', None):
            parts.append(f'By web app: {item.by_web_app_id}')
        # mime_type / referrer / tab_url / request_headers have dedicated Timeline columns,
        # so they are not repeated here.
        if getattr(item, 'site_url', None):
            parts.append(f'Site: {item.site_url}')
        if getattr(item, 'http_method', None):
            parts.append(f'Method: {item.http_method}')
        if getattr(item, 'storage_partition', None):
            parts.append(f'Storage partition: {item.storage_partition}')
        if getattr(item, 'fetched_via_service_worker', None):
            parts.append('Via service worker')
        chain = getattr(item, 'url_chain', None)
        if chain and len(chain) > 1:
            parts.append('Redirect chain: ' + ' -> '.join(chain))
        # In practice only set for shared_proto_db downloads; the History downloads
        # table has a hash column but Chrome never populates it.
        if getattr(item, 'hash', None):
            parts.append(f'SHA-256: {item.hash}')
        if getattr(item, 'transient', None):
            parts.append('Transient')
        return ' | '.join(parts)

    def get_downloads(self, path, database, version, row_type):
        # Set up empty return array
        results = []
        unparsed = ParseFailures('Downloads')
        unknown_codes = collections.Counter()

        log.info(f'Download items from {database}:')

        # Queries for different versions. Columns are cumulative; the version key is the
        # Chrome version a column first appears (per the downloads field-availability chart).
        # embedder_download_data (v100) is intentionally omitted (opaque
        # StoragePartitionConfig -- see documentation/future_work.md).
        _chains = ('downloads_url_chains.url, downloads_url_chains.chain_index '
                   'FROM downloads, downloads_url_chains WHERE downloads_url_chains.id = downloads.id')
        query = {
            115: f'''SELECT downloads.id, downloads.received_bytes, downloads.total_bytes, downloads.state,
                        downloads.start_time, downloads.end_time, downloads.opened, downloads.current_path,
                        downloads.target_path, downloads.danger_type, downloads.interrupt_reason,
                        downloads.referrer, downloads.by_ext_id, downloads.by_ext_name, downloads.etag,
                        downloads.last_modified, downloads.mime_type, downloads.original_mime_type,
                        downloads.guid, downloads.hash, downloads.http_method, downloads.site_url,
                        downloads.tab_url, downloads.tab_referrer_url, downloads.last_access_time,
                        downloads.transient, downloads.by_web_app_id, {_chains}''',
            59:  f'''SELECT downloads.id, downloads.received_bytes, downloads.total_bytes, downloads.state,
                        downloads.start_time, downloads.end_time, downloads.opened, downloads.current_path,
                        downloads.target_path, downloads.danger_type, downloads.interrupt_reason,
                        downloads.referrer, downloads.by_ext_id, downloads.by_ext_name, downloads.etag,
                        downloads.last_modified, downloads.mime_type, downloads.original_mime_type,
                        downloads.guid, downloads.hash, downloads.http_method, downloads.site_url,
                        downloads.tab_url, downloads.tab_referrer_url, downloads.last_access_time,
                        downloads.transient, {_chains}''',
            51:  f'''SELECT downloads.id, downloads.received_bytes, downloads.total_bytes, downloads.state,
                        downloads.start_time, downloads.end_time, downloads.opened, downloads.current_path,
                        downloads.target_path, downloads.danger_type, downloads.interrupt_reason,
                        downloads.referrer, downloads.by_ext_id, downloads.by_ext_name, downloads.etag,
                        downloads.last_modified, downloads.mime_type, downloads.original_mime_type,
                        downloads.guid, downloads.hash, downloads.http_method, downloads.site_url,
                        downloads.tab_url, downloads.tab_referrer_url, {_chains}''',
            37:  f'''SELECT downloads.id, downloads.received_bytes, downloads.total_bytes, downloads.state,
                        downloads.start_time, downloads.end_time, downloads.opened, downloads.current_path,
                        downloads.target_path, downloads.danger_type, downloads.interrupt_reason,
                        downloads.referrer, downloads.by_ext_id, downloads.by_ext_name, downloads.etag,
                        downloads.last_modified, downloads.mime_type, downloads.original_mime_type, {_chains}''',
            30:  f'''SELECT downloads.id, downloads.received_bytes, downloads.total_bytes, downloads.state,
                        downloads.start_time, downloads.end_time, downloads.opened, downloads.current_path,
                        downloads.target_path, downloads.danger_type, downloads.interrupt_reason,
                        downloads.referrer, downloads.by_ext_id, downloads.by_ext_name, downloads.etag,
                        downloads.last_modified, {_chains}''',
            29:  f'''SELECT downloads.id, downloads.received_bytes, downloads.total_bytes, downloads.state,
                        downloads.start_time, downloads.end_time, downloads.opened, downloads.current_path,
                        downloads.target_path, downloads.danger_type, downloads.interrupt_reason,
                        downloads.referrer, {_chains}''',
            26:  f'''SELECT downloads.id, downloads.received_bytes, downloads.total_bytes, downloads.state,
                        downloads.start_time, downloads.end_time, downloads.opened, downloads.current_path,
                        downloads.target_path, downloads.danger_type, downloads.interrupt_reason, {_chains}''',
            16:  '''SELECT downloads.id, downloads.url, downloads.received_bytes, downloads.total_bytes,
                        downloads.state, downloads.full_path, downloads.start_time, downloads.end_time,
                        downloads.opened
                    FROM downloads''',
            1:   '''SELECT downloads.id, downloads.url, downloads.received_bytes, downloads.total_bytes,
                        downloads.state, downloads.full_path, downloads.start_time
                    FROM downloads'''}

        source_item = utils.relpath(os.path.join(path, database), self.profile_path)
        with self._execute_compatible_query(
                path, database, query, version, 'Download items') as cursor:
            if cursor is None:
                return None

            # The downloads_url_chains join returns one row per redirect hop; collapse to one
            # entry per download, collecting the full URL chain (final hop = download URL).
            # Like the shared_proto_db parser, the chain is surfaced in the Interpretation
            # (via url_chain) rather than as duplicate rows.
            downloads_by_id = {}  # id -> {'row': first row, 'chain': {chain_index: url}}
            for row in cursor:
                acc = downloads_by_id.setdefault(row.get('id'), {'row': row, 'chain': {}})
                if row.get('url'):
                    idx = row.get('chain_index')
                    acc['chain'][idx if idx is not None else 0] = row.get('url')

            for download_id, acc in downloads_by_id.items():
                row = acc['row']
                ordered_chain = [acc['chain'][i] for i in sorted(acc['chain'])]
                final_url = ordered_chain[-1] if ordered_chain else row.get('url')
                try:
                    h = row.get('hash')
                    hash_hex = h.hex() if isinstance(h, (bytes, bytearray)) and any(h) else None
                    lat = row.get('last_access_time')
                    new_row = Chrome.DownloadItem(
                        self.profile_path, download_id, final_url, row.get('received_bytes'),
                        row.get('total_bytes'), row.get('state'), row.get('full_path'),
                        utils.to_datetime(row.get('start_time'), self.timezone),
                        utils.to_datetime(row.get('end_time'), self.timezone), row.get('target_path'),
                        row.get('current_path'), row.get('opened'), row.get('danger_type'),
                        row.get('interrupt_reason'), row.get('etag'), row.get('last_modified'),
                        None,  # chain collapsed into url_chain below
                        guid=row.get('guid'), hash=hash_hex, http_method=row.get('http_method'),
                        referrer=row.get('referrer'), site_url=row.get('site_url'),
                        tab_url=row.get('tab_url'), tab_referrer_url=row.get('tab_referrer_url'),
                        mime_type=row.get('mime_type'), original_mime_type=row.get('original_mime_type'),
                        last_access_time=(utils.to_datetime(lat, self.timezone, none_if_unset=True) if lat else None),
                        transient=row.get('transient'), by_ext_id=row.get('by_ext_id'),
                        by_ext_name=row.get('by_ext_name'), by_web_app_id=row.get('by_web_app_id'),
                        url_chain=ordered_chain if len(ordered_chain) > 1 else None)
                except Exception:
                    unparsed.record('download record', 'exception while processing')
                    continue

                new_row.decode_interrupt_reason(unknown_codes)
                new_row.decode_danger_type(unknown_codes)
                new_row.decode_download_state(unknown_codes)
                new_row.timestamp = new_row.start_time
                new_row.create_friendly_status()

                if new_row.full_path is not None:
                    new_row.value = new_row.full_path
                elif new_row.current_path is not None:
                    new_row.value = new_row.current_path
                elif new_row.target_path is not None:
                    new_row.value = new_row.target_path
                else:
                    new_row.value = 'Error retrieving download location'
                    log.error(f' - Error retrieving download location for download "{new_row.url}"')

                new_row.interpretation = self._download_interpretation(new_row)
                new_row.row_type = row_type
                new_row.source_item = source_item
                results.append(new_row)

                # Emit a second Timeline row for the last-access ("opened") event, dated at
                # last_access_time, so it appears separately from the download (start) time.
                if new_row.last_access_time is not None \
                        and new_row.last_access_time != new_row.start_time:
                    opened_row = copy.copy(new_row)
                    opened_row.timestamp = new_row.last_access_time
                    opened_row.row_type = f'{row_type} (opened)'
                    results.append(opened_row)

        log_unknown_download_codes(unknown_codes)
        self.parsed_artifacts.extend(results)
        return unparsed.result(len(results))

    def get_shared_proto_db_downloads(self, path, dir_name):
        # Downloads persisted by Chrome's in-progress DownloadDB in the shared_proto_db
        # LevelDB. Records are keyed "<client_id>_<guid>"; the download client id is "21".
        # Values are serialized download_pb.DownloadDBEntry protos.
        # From https://source.chromium.org/chromium/chromium/src/+/main:components/download/database/proto/download_entry.proto
        from pyhindsight.lib.proto.components.download.database.proto.download_entry_pb2 import DownloadDBEntry
        from pyhindsight.lib.proto.content.browser.download.embedder_download_data_pb2 import EmbedderDownloadData

        # download_pb.DownloadSource (how the download was triggered) -> human-readable.
        # From https://source.chromium.org/chromium/chromium/src/+/main:components/download/database/proto/download_source.proto
        DOWNLOAD_SOURCES = {
            0: 'Unknown', 1: 'Navigation', 2: 'Drag and drop', 3: 'From renderer',
            4: 'Extension API', 5: 'Extension installer', 6: 'Internal API',
            7: 'Web contents API', 8: 'Offline page', 9: 'Context menu', 10: 'Retry',
            11: 'Retry from bubble', 12: 'Toolbar menu',
        }

        results = []
        unparsed = ParseFailures('shared_proto_db downloads')
        unknown_codes = collections.Counter()
        ldb_path = os.path.join(path, dir_name)
        log.info('Downloads (shared_proto_db):')
        log.info(f' - Reading from {ldb_path}')
        source_item = utils.relpath(ldb_path, self.profile_path)

        if not os.path.isdir(ldb_path):
            log.error(f' - {ldb_path} is not a directory')
            return None

        def decode_string16_pickle(raw):
            # target_path/current_path are serialized base::Pickle string16 blobs:
            # <uint32 pickle payload length><uint32 char count><UTF-16-LE chars>...
            if not raw or len(raw) < 8:
                return None
            try:
                _payload_len, char_count = struct.unpack('<II', raw[:8])
                return raw[8:8 + (char_count * 2)].decode('utf-16-le', 'replace')
            except Exception:
                return None

        try:
            ldb_records = ccl_chromium_reader.storage_formats.ccl_leveldb.RawLevelDb(pathlib.Path(ldb_path))
        except ValueError as e:
            log.warning(f' - Error reading records ({e}); possible LevelDB corruption')
            return None

        # Keep the latest (highest-seq) Live record per download guid; the in-progress DB
        # rewrites a download's entry as it progresses, so earlier records are partial
        # snapshots (empty target path, no end time, etc.).
        latest_by_guid = {}
        for record in utils.iterate_leveldb_records(ldb_records, unparsed):
            if record.state.name != 'Live':
                continue
            if not record.user_key.startswith(b'21_'):
                continue
            try:
                entry = DownloadDBEntry.FromString(record.value)
            except Exception as e:
                unparsed.record('shared_proto_db download', f'could not decode ({e})')
                continue
            guid = entry.download_info.guid
            if guid not in latest_by_guid or record.seq > latest_by_guid[guid][0]:
                latest_by_guid[guid] = (record.seq, entry)
        ldb_records.close()

        for guid, (seq, entry) in latest_by_guid.items():
            di = entry.download_info
            ip = di.in_progress_info
            try:
                # How the download was triggered (ukm_info.download_source); History has no
                # equivalent column. Skip the UNKNOWN(0)/absent default.
                download_source = None
                if di.HasField('ukm_info') and di.ukm_info.download_source:
                    download_source = DOWNLOAD_SOURCES.get(
                        di.ukm_info.download_source, str(di.ukm_info.download_source))

                # Non-default storage partition => download from an extension / isolated
                # context. serialized_embedder_download_data is the empty default otherwise.
                storage_partition = None
                if ip.serialized_embedder_download_data:
                    try:
                        spc = EmbedderDownloadData.FromString(
                            ip.serialized_embedder_download_data).storage_partition_config
                        if spc.partition_domain or spc.partition_name:
                            storage_partition = (f'{spc.partition_domain}/{spc.partition_name}'
                                                 + (' (in-memory)' if spc.in_memory else ''))
                    except Exception:
                        pass

                request_headers = {h.key: h.value for h in ip.request_headers} or None

                new_row = Chrome.DownloadItem(
                    self.profile_path, download_id=guid,
                    url=ip.url_chain[-1] if ip.url_chain else '',
                    received_bytes=ip.received_bytes, total_bytes=ip.total_bytes, state=ip.state,
                    full_path=None,
                    start_time=utils.to_datetime(ip.start_time, self.timezone, none_if_unset=True),
                    end_time=utils.to_datetime(ip.end_time, self.timezone, none_if_unset=True),
                    target_path=decode_string16_pickle(ip.target_path),
                    current_path=decode_string16_pickle(ip.current_path),
                    danger_type=ip.danger_type, interrupt_reason=ip.interrupt_reason,
                    etag=ip.etag or None, last_modified=ip.last_modified or None,
                    # Fields overlapping the History downloads schema (parity).
                    guid=guid, hash=ip.hash.hex() if ip.hash else None,
                    referrer=ip.referrer_url or None, site_url=ip.site_url or None,
                    tab_url=ip.tab_url or None, tab_referrer_url=ip.tab_referrer_url or None,
                    mime_type=ip.mime_type or None, original_mime_type=ip.original_mime_type or None,
                    transient=ip.transient or None,
                    # shared_proto_db-only extras.
                    download_source=download_source,
                    url_chain=list(ip.url_chain) if len(ip.url_chain) > 1 else None,
                    request_headers=request_headers,
                    fetched_via_service_worker=ip.fetched_via_service_worker or None,
                    storage_partition=storage_partition)
            except Exception:
                unparsed.record('shared_proto_db download', 'exception while processing')
                continue

            new_row.decode_interrupt_reason(unknown_codes)
            new_row.decode_danger_type(unknown_codes)
            new_row.decode_download_state(unknown_codes)
            new_row.timestamp = new_row.start_time
            new_row.create_friendly_status()

            new_row.value = new_row.target_path or new_row.current_path \
                or 'Error retrieving download location'
            new_row.interpretation = self._download_interpretation(new_row)
            new_row.row_type = 'download (shared_proto_db)'
            new_row.source_item = source_item
            results.append(new_row)

        log_unknown_download_codes(unknown_codes)
        self.parsed_artifacts.extend(results)
        return unparsed.result(len(results))

    def decrypt_cookie(self, encrypted_value):
        """Decryption based on work by Nathan Henrie and Jordan Wright as well as Chromium source:
         - Mac/Linux: http://n8henrie.com/2014/05/decrypt-chrome-cookies-with-python/
         - Windows: https://gist.github.com/jordan-wright/5770442#file-chrome_extract-py
         - Relevant Chromium source code: https://chromium.googlesource.com/chromium/src/+/main/components/os_crypt/
         """
        salt = b'saltysalt'
        iv = b' ' * 16
        length = 16

        def chrome_decrypt(encrypted, key=None):
            # Encrypted cookies should be prefixed with 'v10' according to the
            # Chromium code. Strip it off.
            encrypted = encrypted[3:]

            # Strip padding by taking off number indicated by padding
            # eg if last is '\x0e' then ord('\x0e') == 14, so take off 14.
            def clean(x):
                return x[:-ord(x[-1])]

            cipher = AES.new(key, AES.MODE_CBC, IV=iv)
            decrypted = cipher.decrypt(encrypted)

            return clean(decrypted)

        decrypted_value = "<error>"
        if encrypted_value is not None:
            if len(encrypted_value) >= 2:
                # If running Chrome on Windows
                if sys.platform == 'win32' and self.available_decrypts['windows'] == 1:
                    try:
                        decrypted_value = win32crypt.CryptUnprotectData(encrypted_value, None, None, None, 0)[1]
                    except:
                        decrypted_value = "<encrypted>"
                # If running Chrome on OSX
                elif sys.platform == 'darwin' and self.available_decrypts['mac'] == 1:
                    try:
                        if not self.cached_key:
                            my_pass = keyring.get_password('Chrome Safe Storage', 'Chrome')
                            my_pass = my_pass.encode('utf8')
                            iterations = 1003
                            self.cached_key = PBKDF2(my_pass, salt, length, iterations)
                        decrypted_value = chrome_decrypt(encrypted_value, key=self.cached_key)
                    except:
                        pass
                else:
                    decrypted_value = "<encrypted>"

                # If running Chromium on Linux.
                # Unlike Win/Mac, we can decrypt Linux cookies without the user's pw
                if decrypted_value == "<encrypted>" and self.available_decrypts['linux'] == 1:
                    try:
                        if not self.cached_key:
                            my_pass = 'peanuts'
                            iterations = 1
                            self.cached_key = PBKDF2(my_pass, salt, length, iterations)
                        decrypted_value = chrome_decrypt(encrypted_value, key=self.cached_key)
                    except:
                        pass

        return decrypted_value

    def get_cookies(self, path, database, version):
        # Set up empty return array
        results = []

        log.info(f'Cookie items from {database}:')

        # Queries for different versions
        query = {103: '''SELECT cookies.host_key, cookies.path, cookies.name, cookies.value, cookies.creation_utc,
                            cookies.last_access_utc, cookies.expires_utc, cookies.last_update_utc, 
                            cookies.is_secure AS secure, cookies.is_httponly AS httponly, 
                            cookies.is_persistent AS persistent, cookies.has_expires, cookies.priority, 
                            cookies.encrypted_value, cookies.top_frame_site_key
                        FROM cookies''',
                 94: '''SELECT cookies.host_key, cookies.path, cookies.name, cookies.value, cookies.creation_utc,
                            cookies.last_access_utc, cookies.expires_utc, cookies.is_secure AS secure, 
                            cookies.is_httponly AS httponly, cookies.is_persistent AS persistent, 
                            cookies.has_expires, cookies.priority, cookies.encrypted_value, cookies.top_frame_site_key
                        FROM cookies''',
                 66: '''SELECT cookies.host_key, cookies.path, cookies.name, cookies.value, cookies.creation_utc,
                            cookies.last_access_utc, cookies.expires_utc, cookies.is_secure AS secure, 
                            cookies.is_httponly AS httponly, cookies.is_persistent AS persistent, 
                            cookies.has_expires, cookies.priority, cookies.encrypted_value
                        FROM cookies''',
                 33: '''SELECT cookies.host_key, cookies.path, cookies.name, cookies.value, cookies.creation_utc,
                            cookies.last_access_utc, cookies.expires_utc, cookies.secure, cookies.httponly,
                            cookies.persistent, cookies.has_expires, cookies.priority, cookies.encrypted_value
                        FROM cookies''',
                 28: '''SELECT cookies.host_key, cookies.path, cookies.name, cookies.value, cookies.creation_utc,
                            cookies.last_access_utc, cookies.expires_utc, cookies.secure, cookies.httponly,
                            cookies.persistent, cookies.has_expires, cookies.priority
                        FROM cookies''',
                 17: '''SELECT cookies.host_key, cookies.path, cookies.name, cookies.value, cookies.creation_utc,
                            cookies.last_access_utc, cookies.expires_utc, cookies.secure, cookies.httponly,
                            cookies.persistent, cookies.has_expires
                        FROM cookies''',
                 1:  '''SELECT cookies.host_key, cookies.path, cookies.name, cookies.value, cookies.creation_utc,
                            cookies.last_access_utc, cookies.expires_utc, cookies.secure, cookies.httponly
                        FROM cookies'''}

        source_item = utils.relpath(os.path.join(path, database), self.profile_path)
        with self._execute_compatible_query(path, database, query, version, 'Cookie items') as cursor:
            if cursor is None:
                return None

            for row in cursor:
                if row.get('encrypted_value') is not None:
                    if len(row.get('encrypted_value')) >= 2:
                        cookie_value = self.decrypt_cookie(row.get('encrypted_value'))
                    else:
                        cookie_value = row.get('value')
                else:
                    cookie_value = row.get('value')

                # Create a base cookie item with all shared data
                base_cookie = Chrome.CookieItem(
                    self.profile_path, row.get('host_key'), row.get('path'), row.get('name'), cookie_value,
                    utils.to_datetime(row.get('creation_utc'), self.timezone),
                    utils.to_datetime(row.get('last_access_utc'), self.timezone), row.get('secure'),
                    row.get('httponly'), row.get('persistent'), row.get('has_expires'),
                    utils.to_datetime(row.get('expires_utc'), self.timezone), row.get('priority'),
                    row.get('top_frame_site_key'))

                base_cookie.url = base_cookie.host_key + base_cookie.path
                if base_cookie.top_frame_site_key:
                    base_cookie.url += f' ({base_cookie.top_frame_site_key})'

                base_cookie.source_item = source_item
                # Pre-v103 cookie DBs have no last_update_utc column; none_if_unset avoids
                # logging a parse warning per row and fabricating an epoch-0 timestamp.
                base_cookie.last_update_utc = utils.to_datetime(
                    row.get('last_update_utc'), self.timezone, none_if_unset=True)
                zero_timestamp = utils.to_datetime(0, self.timezone)

                # Create the row for when the cookie was created
                created_row = copy.copy(base_cookie)
                created_row.row_type = 'cookie (created)'
                created_row.timestamp = created_row.creation_utc
                results.append(created_row)

                # If the cookie was created and accessed at the same time (only used once), or if the last accessed
                # time is 0 (happens on iOS), don't create an accessed row
                if base_cookie.last_access_utc not in (base_cookie.creation_utc, zero_timestamp):
                    accessed_row = copy.copy(base_cookie)
                    accessed_row.row_type = 'cookie (accessed)'
                    accessed_row.timestamp = accessed_row.last_access_utc
                    results.append(accessed_row)

                # Create row for last update time if it exists and is different from other timestamps
                if base_cookie.last_update_utc and base_cookie.last_update_utc != zero_timestamp \
                        and base_cookie.last_update_utc not in (base_cookie.creation_utc, base_cookie.last_access_utc):
                    updated_row = copy.copy(base_cookie)
                    updated_row.row_type = 'cookie (updated)'
                    updated_row.timestamp = updated_row.last_update_utc
                    results.append(updated_row)

        self.parsed_artifacts.extend(results)
        return len(results)

    def get_login_data(self, path, database, version):
        # Set up empty return array
        results = []

        log.info(f'Login items from {database}:')

        # Queries for "logins" table for different versions
        # logins.id, the key of the login's sync metadata, was added in Chrome 73.
        query = {78:  '''SELECT id, origin_url, action_url, username_element, username_value, password_element,
                            password_value, date_created, date_last_used, blacklisted_by_user, 
                            times_used FROM logins''',
                 73:  '''SELECT id, origin_url, action_url, username_element, username_value, password_element,
                            password_value, date_created, blacklisted_by_user, times_used FROM logins''',
                 29:  '''SELECT origin_url, action_url, username_element, username_value, password_element,
                            password_value, date_created, blacklisted_by_user, times_used FROM logins''',
                 6:  '''SELECT origin_url, action_url, username_element, username_value, password_element,
                            password_value, date_created, blacklisted_by_user FROM logins'''}

        source_item = utils.relpath(os.path.join(path, database), self.profile_path)
        with self._execute_compatible_query(path, database, query, version, 'Login items') as cursor:
            if cursor is None:
                return None

            for row in cursor:
                if row.get('blacklisted_by_user') == 1:
                    never_save_row = Chrome.LoginItem(
                        self.profile_path, utils.to_datetime(row.get('date_created'), self.timezone),
                        url=row.get('origin_url'), name=row.get('username_element'),
                        value='', count=row.get('times_used'),
                        interpretation='User chose to "Never save password" for this site',
                        login_id=row.get('id'))
                    never_save_row.row_type = 'login (never save)'
                    never_save_row.source_item = source_item
                    results.append(never_save_row)

                elif row.get('username_value'):
                    interpretation_str = 'User chose to save the credentials entered'
                    if row.get('times_used') and row.get('times_used') > 0:
                        interpretation_str += f' (times used: {row.get("times_used")})'

                    username_row = Chrome.LoginItem(
                        self.profile_path, utils.to_datetime(row.get('date_created'), self.timezone),
                        url=row.get('origin_url'), name=row.get('username_element'),
                        value=row.get('username_value'), count=row.get('times_used'),
                        interpretation=interpretation_str, login_id=row.get('id'))
                    username_row.row_type = 'login (saved credentials)'
                    username_row.source_item = source_item
                    results.append(username_row)

                    # 'date_last_used' was added in v78; some older records may have small, invalid values; skip them.
                    if row.get('date_last_used') and int(row.get('date_last_used')) > 13100000000000000:
                        interpretation_str = 'User tried to log in with this username (may or may not have succeeded)'
                        if row.get('times_used') and row.get('times_used') > 0:
                            interpretation_str += f'; times used: {row.get("times_used")})'

                        username_row = Chrome.LoginItem(
                            self.profile_path, utils.to_datetime(row.get('date_last_used'), self.timezone),
                            url=row.get('origin_url'), name=row.get('username_element'),
                            value=row.get('username_value'), count=row.get('times_used'),
                            interpretation=interpretation_str, login_id=row.get('id'))
                        username_row.row_type = 'login (username)'
                        username_row.source_item = source_item
                        results.append(username_row)

                # Emitted whether or not the value can be read. That a credential was
                # saved for a site is a finding on its own, and it used to disappear
                # along with the value on any machine without Windows decryption, so
                # the same profile answered differently depending on the examiner's OS.
                # Cookies and autofill already keep the row and mark it '<encrypted>';
                # this is the same convention, not a new one. Not for a "never save" entry:
                # Chrome stores an encrypted empty string for those, not NULL.
                if row.get('password_value') is not None and row.get('blacklisted_by_user') != 1:
                    password = None
                    if self.available_decrypts['windows'] == 1:
                        try:
                            password = win32crypt.CryptUnprotectData(
                                row.get('password_value').decode(), None, None, None, 0)[1]
                        except Exception:
                            password = None
                    if password is None:
                        # Handles the macOS and Linux keys as well, and returns
                        # '<encrypted>' when it cannot read the value at all.
                        password = self.decrypt_cookie(row.get('password_value'))

                    password_row = Chrome.LoginItem(
                        self.profile_path, utils.to_datetime(row.get('date_created'), self.timezone),
                        url=row.get('origin_url'), name=row.get('password_element'),
                        value=password, count=row.get('times_used'),
                        interpretation='User chose to save the credentials entered',
                        login_id=row.get('id'))
                    password_row.row_type = 'login (password)'
                    password_row.source_item = source_item
                    results.append(password_row)

        # Queries for "stats" table for different versions
        query = {48: '''SELECT origin_domain, username_value, dismissal_count, update_time FROM stats'''}

        with self._execute_compatible_query(path, database, query, version, 'Login Stat items') as cursor:
            if cursor is not None:
                for row in cursor:
                    stats_row = Chrome.LoginItem(
                        self.profile_path, utils.to_datetime(row.get('update_time'), self.timezone),
                        url=row.get('origin_domain'), name='',
                        value=row.get('username_value'), count=row.get('dismissal_count'),
                        interpretation=f'User declined to save the password for this site '
                                       f'(dismissal count: {row.get("dismissal_count")})')
                    stats_row.row_type = 'login (declined save)'
                    stats_row.source_item = source_item
                    results.append(stats_row)

        self.parsed_artifacts.extend(results)
        return len(results)

    def get_autofill(self, path, database, version):
        # Set up empty return array
        results = []

        log.info(f'Autofill items from {database}:')

        # Queries for different versions
        query = {35: '''SELECT autofill.date_created, autofill.date_last_used, autofill.name, autofill.value,
                        autofill.count FROM autofill''',
                 2: '''SELECT autofill_dates.date_created, autofill.name, autofill.value, autofill.count
                        FROM autofill, autofill_dates WHERE autofill.pair_id = autofill_dates.pair_id'''}

        source_item = utils.relpath(os.path.join(path, database), self.profile_path)
        with self._execute_compatible_query(
                path, database, query, version, 'Autofill items') as cursor:
            if cursor is None:
                return None

            for row in cursor:
                autofill_value = row.get('value')
                if isinstance(autofill_value, bytes):
                    autofill_value = '<encrypted>'

                created_item = Chrome.AutofillItem(
                    self.profile_path, utils.to_datetime(row.get('date_created'), self.timezone),
                    row.get('name'), autofill_value, row.get('count'))
                created_item.source_item = source_item
                results.append(created_item)

                if row.get('date_last_used') and row.get('count') > 1:
                    last_used_item = Chrome.AutofillItem(
                        self.profile_path, utils.to_datetime(row.get('date_last_used'), self.timezone),
                        row.get('name'), autofill_value, row.get('count'))
                    last_used_item.source_item = source_item
                    results.append(last_used_item)

        self.parsed_artifacts.extend(results)
        return len(results)

    # AutocompleteMatchType values, named as AutocompleteMatchType::ToString() names them.
    # Source: components/omnibox/browser/autocomplete_match_type.{h,cc} at Chrome 145.0.7620.0.
    SHORTCUT_MATCH_TYPES = (
        'url-what-you-typed', 'history-url', 'history-title', 'history-body', 'history-keyword',
        'navsuggest', 'search-what-you-typed', 'search-history', 'search-suggest',
        'search-suggest-entity', 'search-suggest-infinite', 'search-suggest-personalized',
        'search-suggest-profile', 'search-other-engine', 'extension-app', 'contact', 'bookmark-title',
        'navsuggest-personalized', 'search-calculator-answer', 'url-from-clipboard', 'voice-suggest',
        'physical-web', 'physical-web-overflow', 'tab-search', 'document', 'pedal',
        'text-from-clipboard', 'image-from-clipboard', 'query-tiles', 'navsuggest-tiles', 'open-tab',
        'history-cluster', 'null-result-message', 'starter-pack', 'most-visited-site-tile',
        'organic-repeatable-query-tile', 'history-embeddings', 'featured-enterprise-search',
        'history-embeddings-answer', 'tab-group')

    # Before Shortcuts schema v1 (which added the meta table), types 9 to 12 meant these.
    # The v1 migration renumbered them to 13 to 16 (shortcuts_database.cc, DoMigration case 1),
    # so a database with no meta table still uses the old numbers.
    SHORTCUT_PRE_V1_MATCH_TYPES = {
        9: 'search-other-engine', 10: 'extension-app', 11: 'contact', 12: 'bookmark-title'}

    # AutocompleteMatch::DocumentType (components/omnibox/browser/autocomplete_match.h).
    SHORTCUT_DOCUMENT_TYPES = (
        None, 'Drive doc', 'Drive form', 'Drive sheet', 'Drive slides', 'Drive image', 'Drive PDF',
        'Drive video', 'Drive folder', 'Drive file')

    @staticmethod
    def shortcut_match_type(value, pre_v1=False):
        # Anything but an integer (a REAL or TEXT a damaged database left in the INTEGER
        # column) is shown as it is, so the rest of the row is still kept.
        if value is None:
            return None
        if not isinstance(value, int) or isinstance(value, bool):
            return f'unknown match type {value!r}'
        if pre_v1 and value in Chrome.SHORTCUT_PRE_V1_MATCH_TYPES:
            return Chrome.SHORTCUT_PRE_V1_MATCH_TYPES[value]
        if 0 <= value < len(Chrome.SHORTCUT_MATCH_TYPES):
            return Chrome.SHORTCUT_MATCH_TYPES[value]
        return f'unknown match type {value}'

    @staticmethod
    def shortcut_document_type(value):
        if value is None or value == 0:
            return None
        if not isinstance(value, int) or isinstance(value, bool):
            return f'unknown document type {value!r}'
        if 0 < value < len(Chrome.SHORTCUT_DOCUMENT_TYPES):
            return Chrome.SHORTCUT_DOCUMENT_TYPES[value]
        return f'unknown document type {value}'

    def get_shortcuts(self, path, database, version):
        """Parse omni_box_shortcuts: text typed in the omnibox and the suggestion the user chose.

        Chrome writes a row when a suggestion is opened from the omnibox, keyed on the typed
        text and the chosen URL, and updates last_access_time and number_of_hits each time
        the same choice is made again. text keeps the case the user typed; fill_into_edit is
        what the suggestion put in the omnibox; contents and description are what the
        dropdown showed. last_access_time is a WebKit timestamp in microseconds, although
        shortcuts_database.h still says seconds.

        Chrome rewrites the type before storing a shortcut (GetTypeForShortcut in
        shortcuts_backend.cc): every default-engine search type becomes SEARCH_HISTORY
        ('search-history') and a typed or suggested URL becomes HISTORY_URL ('history-url').
        Neither means the suggestion came from History; match_type keeps Chrome's name.

        Only the omnibox writes rows, and only after the navigation succeeds: a 404 or an
        unresolvable host leaves none. The New Tab Page search box, bookmarks, links and
        Incognito write none either. Pasting a URL and pressing Enter does write one.

        Deleting history removes shortcuts by URL. A search shortcut stores a rebuilt
        search URL (...search?q=<text>&oq=&sourceid=chrome&ie=UTF-8) that never matches a
        URL in History, so search shortcuts survive history deletion, including "Clear
        browsing data". A typed bare domain keeps its pre-redirect URL. These behaviours,
        and last_access_time falling within 0.3 s of the Enter key press, were observed on
        Chrome 158 on macOS, December 2026.

        Source: components/omnibox/browser/shortcuts_database.{h,cc}, shortcuts_backend.cc;
        chrome/browser/ui/omnibox/chrome_omnibox_client.cc (OnSuccessfulNavigation).
        """
        results = []
        unparsed = ParseFailures('Shortcuts')

        log.info(f'Shortcuts items from {database}:')

        # SELECT * because the columns depend on the database's own schema version, not the
        # Chrome version: fill_into_edit, transition, type and keyword were added in v0 and
        # document_type in v2. A column the database lacks is just absent from the row.
        query = {1: 'SELECT * FROM omni_box_shortcuts'}

        source_item = utils.relpath(os.path.join(path, database), self.profile_path)
        with self._execute_compatible_query(
                path, database, query, version, 'Shortcuts items') as cursor:
            if cursor is None:
                return None

            pre_v1 = cursor.connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'meta'").fetchone() is None

            # Rows read before a later read error (a corrupt page, say) still go out, so the
            # driver can report the artifact as partial instead of failed.
            try:
                for position, row in enumerate(cursor):
                    # A damaged or edited row (a REAL or text type, say) costs only that row.
                    try:
                        text = row.get('text')
                        fill_into_edit = row.get('fill_into_edit')
                        match_type = self.shortcut_match_type(row.get('type'), pre_v1)
                        document_type = self.shortcut_document_type(row.get('document_type'))
                        transition = utils.decode_page_transition(row.get('transition'))
                        # An unreadable time stays empty rather than becoming the 1970 epoch.
                        # quiet because the warning below says which row it was.
                        raw_time = row.get('last_access_time')
                        last_access = utils.to_datetime(
                            raw_time, self.timezone, quiet=True, none_if_unset=True,
                            none_on_failure=True)
                        if last_access is None and raw_time not in (None, 0, 0xffffffffffffffff):
                            log.warning(f' - Shortcut row {position} (id {row.get("id")}): '
                                        f'could not read last_access_time {raw_time!r}')
                        item = Chrome.OmniboxShortcutItem(
                            self.profile_path, last_access,
                            text, fill_into_edit, row.get('url'), contents=row.get('contents'),
                            description=row.get('description'), keyword=row.get('keyword'),
                            transition=transition, match_type=match_type,
                            document_type=document_type, number_of_hits=row.get('number_of_hits'))
                    except Exception as e:
                        # The position keeps two rows with a NULL id from collapsing into one
                        # failure.
                        unparsed.record(f'shortcut row {position} (id {row.get("id")})',
                                        f'exception while processing ({e})')
                        continue
                    item.source_item = source_item
                    results.append(item)
            finally:
                self.parsed_artifacts.extend(results)

        return unparsed.result(len(results))

    def get_dips(self, path, database, version):
        # Set up empty return array
        results = []

        log.info(f'DIPS items from {database}:')

        # Queries for different versions
        query = {114: '''SELECT site, first_bounce_time, first_site_storage_time, first_stateful_bounce_time, 
                           first_user_interaction_time, last_bounce_time, last_site_storage_time, 
                           last_stateful_bounce_time, last_user_interaction_time
                         FROM bounces''',
                 117: '''SELECT site, first_bounce_time, first_site_storage_time, first_stateful_bounce_time, 
                           first_user_interaction_time, first_web_authn_assertion_time, last_bounce_time, 
                           last_site_storage_time, last_stateful_bounce_time, last_user_interaction_time,
                           last_web_authn_assertion_time
                        FROM bounces''',
                 134: '''SELECT site, first_bounce_time, first_site_storage_time, first_stateful_bounce_time, 
                            first_user_activation_time, first_web_authn_assertion_time, last_bounce_time, 
                            last_site_storage_time, last_stateful_bounce_time, last_user_activation_time,
                            last_web_authn_assertion_time
                        FROM bounces''',
                 142: '''SELECT site, first_bounce_time, first_user_activation_time, first_web_authn_assertion_time,
                                last_bounce_time, last_user_activation_time, last_web_authn_assertion_time
                         FROM bounces'''
                 }

        columns = ['first_bounce_time', 'first_site_storage_time', 'first_stateful_bounce_time',
                   'first_user_interaction_time', 'first_user_activation_time', 'last_bounce_time',
                   'last_site_storage_time', 'last_stateful_bounce_time', 'last_user_activation_time',
                   'last_user_interaction_time', 'first_web_authn_assertion_time',
                   'last_web_authn_assertion_time']

        source_item = utils.relpath(os.path.join(path, database), self.profile_path)
        with self._execute_compatible_query(
                path, database, query, version, 'DIPS items') as cursor:
            if cursor is None:
                return None

            for row in cursor:
                for column in columns:
                    if not row.get(column):
                        continue

                    dips_record = Chrome.SiteSetting(
                        self.profile_path, row['site'], utils.to_datetime(row.get(column), self.timezone),
                        column, '', '')
                    dips_record.row_type = 'site setting (dips)'
                    dips_record.source_item = source_item
                    results.append(dips_record)

        self.parsed_artifacts.extend(results)
        return len(results)

    def get_dips_popups(self, path, database, version):
        # Set up empty return array
        results = []

        log.info(f'DIPS Popups items from {database}:')

        # Queries for different versions
        query = {117: '''SELECT opener_site, popup_site, last_popup_time FROM popups''',
                 133: '''SELECT opener_site, popup_site, last_popup_time, is_authentication_interaction FROM popups'''}

        source_item = utils.relpath(os.path.join(path, database), self.profile_path)

        with self._execute_compatible_query(
                path, database, query, version, 'DIPS Popup items') as cursor:
            if cursor is None:
                return None

            for row in cursor:
                if row.get('is_authentication_interaction'):
                    name = 'Opened an authentication popup on:'
                else:
                    name = 'Opened a popup on:'

                dips_popup_record = Chrome.SiteSetting(
                    self.profile_path, row['opener_site'],
                    utils.to_datetime(row.get('last_popup_time'), self.timezone),
                    name, row['popup_site'], '')
                dips_popup_record.row_type = 'site setting (dips)'
                dips_popup_record.source_item = source_item
                results.append(dips_popup_record)

        self.parsed_artifacts.extend(results)
        return len(results)

    def get_network_action_predictor(self, path, database, version):
        """Parse network_action_predictor: text typed in the omnibox, paired with URLs suggested for it.

        For each string typed while the omnibox dropdown is open, Chrome keeps every URL in
        the dropdown. When the user opens one of them, each kept (text, URL) pair gets a hit
        if its URL is the one opened and a miss otherwise. Typing "mail" one letter at a time
        and choosing mail.google.com therefore leaves a hit on "m", "ma", "mai" and "mail".
        The text is lowercased first. Pasting a URL and pressing Enter records one row for
        the whole pasted text and none for its prefixes. There is no time column.

        At each launch Chrome deletes rows whose URL is not in History. After a restart,
        the remaining rows point to URLs that were in History; rows for searches usually
        go, because the stored search URL differs from the one History records. Rows for
        failed navigations (404s, unresolvable hosts) are written, then pruned the same
        way. Deleting history removes the matching rows too. The New Tab Page search box
        wrote no rows. All of this was observed on Chrome 158 on macOS, December 2026.
        Chrome is also meant to drop rows whose URL was last visited long ago; that has not
        been tested.

        Source: chrome/browser/predictors/autocomplete_action_predictor.cc
        (RegisterTransitionalMatches, OnOmniboxOpenedUrl, UpdateDatabaseFromTransitionalMatches,
        DeleteOldEntries).
        """
        results = []

        log.info(f'Network Action Predictor items from {database}:')

        # The columns have not changed since the table was added, so one query serves every
        # version; 1 is the lowest key _execute_compatible_query can select.
        query = {1: '''SELECT user_text, url, number_of_hits, number_of_misses
                       FROM network_action_predictor'''}

        source_item = utils.relpath(os.path.join(path, database), self.profile_path)
        with self._execute_compatible_query(
                path, database, query, version, 'Network Action Predictor items') as cursor:
            if cursor is None:
                return None

            # Rows read before a later read error still go out, so the driver can report
            # the artifact as partial instead of failed.
            try:
                for row in cursor:
                    item = Chrome.OmniboxPredictionItem(
                        self.profile_path, row.get('user_text'), row.get('url'),
                        row.get('number_of_hits'), row.get('number_of_misses'))
                    item.source_item = source_item
                    results.append(item)
            finally:
                self.parsed_artifacts.extend(results)

        return len(results)

    def get_bookmarks(self, path, file, version):
        # Set up empty return array
        results = []
        source_item = utils.relpath(os.path.join(path, file), self.profile_path)

        log.info(f'Bookmark items from {file}:')

        # Connect to 'Bookmarks' JSON file
        bookmarks_path = os.path.join(path, file)

        try:
            with open(bookmarks_path, encoding='utf-8', errors='replace') as f:
                decoded_json = json.loads(f.read())
        except Exception as e:
            log.error(f' - Error parsing "{bookmarks_path}": {e} '
                      f'({self.describe_file_contents(bookmarks_path)})')
            return None

        try:
            log.info(f' - Reading from file "{bookmarks_path}"')

            # TODO: sync_id
            def process_bookmark_children(parent, children):
                for child in children:
                    if child['type'] == 'url':
                        bm = Chrome.BookmarkItem(
                            self.profile_path, utils.to_datetime(child['date_added'], self.timezone),
                            child['name'], child['url'], parent, bookmark_id=child.get('id'))
                        bm.source_item = source_item
                        results.append(bm)

                    elif child['type'] == 'folder':
                        new_parent = parent + ' > ' + child['name']
                        bm = Chrome.BookmarkFolderItem(
                            self.profile_path, utils.to_datetime(child['date_added'], self.timezone),
                            child['date_modified'], child['name'], parent, bookmark_id=child.get('id'))
                        bm.source_item = source_item
                        results.append(bm)
                        process_bookmark_children(new_parent, child['children'])

            for top_level_folder in list(decoded_json['roots'].keys()):
                if top_level_folder == 'synced':
                    if decoded_json['roots'][top_level_folder]['children'] is not None:
                        process_bookmark_children(f"Synced > {decoded_json['roots'][top_level_folder]['name']}",
                                                  decoded_json['roots'][top_level_folder]['children'])
                elif top_level_folder != 'sync_transaction_version' and top_level_folder != 'meta_info':
                    if decoded_json['roots'][top_level_folder]['children'] is not None:
                        process_bookmark_children(decoded_json['roots'][top_level_folder]['name'],
                                                  decoded_json['roots'][top_level_folder]['children'])

            self.parsed_artifacts.extend(results)
            return len(results)

        except:
            log.error(f' - Error parsing "{bookmarks_path}"')
            return None

    def get_top_sites(self, path, database):
        """Parse the Top Sites database: Chrome's ranked list of most-visited sites.

        Chrome fills the New Tab Page's "Most visited sites" tiles from this list. It is
        built from History, so a row means the site was visited often or recently, not
        that its tile was ever clicked. Chrome fills it even if the New Tab Page is never
        opened (seen on Chrome 158), so an empty or missing file says nothing about New Tab
        Page use. Removing a tile from the New Tab Page does not remove its URL from this
        list. url_rank is 0-based (rank=0 is the first tile); -1 marks a URL added but not
        yet ranked, or in v3 a forced one (below). redirects, when kept, is the space-separated chain of URLs that led to
        the page.

        The schema has changed with the database's own version number (in its meta table),
        not with Chrome's, so the columns are read from the table:

        - v3 (deprecated, razed by Chrome since 2022): table `thumbnails`, with
          `redirects` and `last_updated`, when Chrome last took a thumbnail of the page or,
          for a row with none, a time it filled in. Only this schema has times, and
          neither is a visit time. It can also hold "forced" URLs, which are not in the
          most-visited list: Chrome asked for a thumbnail of the page (to draw its New Tab
          Page tile, for one), so it will take one the next time the page is visited. Their
          rank is -1 and `last_forced` is when Chrome last asked. Each gets a second row,
          at that time.
        - v4: table `top_sites(url, url_rank, title, redirects)`.
        - v5: table `top_sites(url, url_rank, title)`.

        Source: components/history/core/browser/top_sites_database.cc.
        """
        results = []
        log.info(f'Top Sites items from {database}:')
        source_item = utils.relpath(os.path.join(path, database), self.profile_path)

        conn = utils.open_sqlite_db(self, path, database)
        if not conn:
            return None
        try:
            try:
                tables = {row['name'] for row in conn.execute(
                    "SELECT name FROM sqlite_schema WHERE type='table'")}
                table = 'top_sites' if 'top_sites' in tables else 'thumbnails' if 'thumbnails' in tables else None
                if table is None:
                    log.warning(f' - No top_sites or thumbnails table in {database}')
                    utils.note_open_failure(self, path, database, 'no top_sites or thumbnails table')
                    return None
                columns = {row['name'] for row in conn.execute(f'PRAGMA table_info("{table}")')}
                wanted = [c for c in ('url', 'url_rank', 'title', 'redirects', 'last_updated', 'last_forced')
                          if c in columns]
                cursor = conn.execute(f'SELECT {", ".join(wanted)} FROM "{table}" ORDER BY url_rank')
            except sqlite3.Error as e:
                log.error(f' - Error reading {database}: {e}')
                utils.note_open_failure(self, path, database, str(e))
                return None

            # Rows read before a later read error still go out, so the driver can report
            # the artifact as partial instead of failed.
            try:
                for row in cursor:
                    results.extend(self._top_site_items(row, source_item))
            finally:
                self.parsed_artifacts.extend(results)
        finally:
            conn.close()

        return len(results)

    def _time_or_unreadable(self, raw_time):
        """Return (datetime, None), or (None, raw_time) for a stored time that can't be read.

        raw_time is in WebKit microseconds, whatever its size.

        An unset time (NULL, 0 or all ones) is (None, None).
        """
        # to_datetime turns a value too large to convert into datetime.max (year 9999)
        # rather than failing, which would read as a real time here.
        try:
            too_large = int(raw_time) >= utils.MAX_CONVERTIBLE_WEBKIT_MICROSECONDS
        except (TypeError, ValueError, OverflowError):
            too_large = False
        # quiet because each caller's warning says which row it was.
        converted = None if too_large else utils.to_datetime(
            raw_time, self.timezone, quiet=True, none_if_unset=True, none_on_failure=True, unit='webkit_us')
        if converted is None and raw_time not in (None, 0, 0xffffffffffffffff):
            return None, raw_time
        return converted, None

    # favicons.icon_type and icon_mapping.page_url_type.
    # Source: ToPersistedIconType in components/favicon/core/favicon_database.cc, and
    # PageUrlType in components/favicon/core/favicon_types.h.
    FAVICON_ICON_TYPES = {
        0: 'invalid', 1: 'favicon', 2: 'touch-icon', 4: 'touch-precomposed-icon', 8: 'web-manifest-icon'}
    FAVICON_PAGE_URL_TYPES = {0: 'regular', 1: 'redirect'}

    def get_favicons(self, path, database):
        """Parse the Favicons database: the page URLs Chrome has stored an icon for.

        One row per page URL, however many icons and sizes it has. A row says Chrome stored
        an icon for that page; it does not say the page was visited, or that a page missing
        from History was deleted from it:

        - Chrome fetches some icons on demand, for pages with no visit here (its source
          notes "there is no corresponding visit"). Those have last_requested set and
          last_updated 0.
        - Browsers store icons for their own pages and default tiles. An Edge profile in
          the test corpus (magnet.ctf_2023) has them for shopping and social sites that are
          not in its History, with last_updated set like any other.
        - Deleting a URL from History also deletes its icon mapping unless the page is
          bookmarked, and clearing all history clears all icons but those.

        The timestamp is the icon's, not the page's, and an icon is shared by every page
        that uses it. last_updated is when Chrome stored the icon, and is set to 0 to make
        it fetch the icon again. The latest last_updated of the page's icons is used, or the
        latest last_requested if none has one. A page whose icons have no time is kept
        without one.

        Columns are read from the tables, so a database without icon_mapping.page_url_type
        (new in schema v9) or favicon_bitmaps.last_requested is still read.

        Source: components/favicon/core/favicon_database.cc and
        components/history/core/browser/expire_history_backend.cc.
        """
        pages = {}
        results = []
        unparsed = ParseFailures('Favicons')
        log.info(f'Favicon items from {database}:')
        source_item = utils.relpath(os.path.join(path, database), self.profile_path)

        conn = utils.open_sqlite_db(self, path, database)
        if not conn:
            return None
        try:
            try:
                columns = {table: {row['name'] for row in conn.execute(f'PRAGMA table_info({table})')}
                           for table in ('icon_mapping', 'favicons', 'favicon_bitmaps')}
                if not {'page_url', 'icon_id'} <= columns['icon_mapping']:
                    log.warning(f' - No icon_mapping table with page_url and icon_id in {database}')
                    return None

                wanted, joins = ['m.rowid AS mapping_id', 'm.page_url'], ''
                if 'page_url_type' in columns['icon_mapping']:
                    wanted.append('m.page_url_type')
                # A table without the column it is joined on is left out and reported, so that
                # the page URLs are still read.
                for table, key in (('favicons', 'id'), ('favicon_bitmaps', 'icon_id')):
                    if columns[table] and key not in columns[table]:
                        unparsed.source(f'{source_item} ({table})', f'no {key} column')
                        columns[table] = set()
                if columns['favicons']:
                    wanted += [f'f.{name}{alias}' for name, alias in (('url', ' AS icon_url'), ('icon_type', ''))
                               if name in columns['favicons']]
                    joins += ' LEFT JOIN favicons f ON f.id = m.icon_id'
                if columns['favicon_bitmaps']:
                    wanted += [f'b.{name}' for name in ('last_updated', 'last_requested')
                               if name in columns['favicon_bitmaps']]
                    joins += ' LEFT JOIN favicon_bitmaps b ON b.icon_id = m.icon_id'
                cursor = conn.execute(f'SELECT {", ".join(wanted)} FROM icon_mapping m{joins} ORDER BY m.rowid')
            except sqlite3.Error as e:
                log.error(f' - Error reading {database}: {e}')
                return None

            # Rows read before a later read error still go out, so the driver can report
            # the artifact as partial instead of failed.
            try:
                for row in cursor:
                    if row.get('page_url') is None:
                        unparsed.record(f'icon_mapping row {row.get("mapping_id")}', 'no page_url')
                        continue
                    pages.setdefault(row['page_url'], []).append(row)
            finally:
                results.extend(self._favicon_page_item(page_url, rows, source_item)
                               for page_url, rows in pages.items())
                self.parsed_artifacts.extend(results)
        finally:
            conn.close()

        return unparsed.result(len(results))

    def _favicon_page_item(self, page_url, rows, source_item):
        """Build one FaviconPageItem from every icon and bitmap row of a page URL."""
        def distinct(name, labels=None):
            values = dict.fromkeys(row[name] for row in rows if row.get(name) is not None)
            return [labels.get(value, f'unknown ({value!r})') for value in values] if labels else list(values)

        unreadable_times = []

        def latest(name):
            times = []
            for raw_time in distinct(name):
                converted, unreadable = self._time_or_unreadable(raw_time)
                if converted is not None:
                    times.append(converted)
                elif unreadable is not None:
                    unreadable_times.append(f'{name}={unreadable!r}')
                    log.warning(f' - Favicons row for {page_url}: could not read {name} {unreadable!r}')
            # Compared in UTC: datetimes sharing a timezone are compared by their local clock
            # time, which picks the earlier one across the hour a clock change repeats.
            return max(times, key=lambda when: when.astimezone(datetime.UTC), default=None)

        item = Chrome.FaviconPageItem(
            self.profile_path, page_url, icon_urls=distinct('icon_url'),
            icon_types=distinct('icon_type', self.FAVICON_ICON_TYPES),
            page_url_type=' '.join(distinct('page_url_type', self.FAVICON_PAGE_URL_TYPES)) or None,
            last_updated=latest('last_updated'), last_requested=latest('last_requested'),
            unreadable_times=unreadable_times)
        item.source_item = source_item
        return item

    def _top_site_items(self, row, source_item):
        """Build the TopSiteItems for a Top Sites row: one, or two if it has a forced time."""
        # Redirects are stored space-separated and kept as stored, except that a chain
        # of one that is just the URL itself is not repeated.
        redirects = row.get('redirects')
        if isinstance(redirects, str) and redirects.split() == [row.get('url')]:
            redirects = None

        def read_time(column):
            """The column's time, and its stored value if it isn't one."""
            # An unreadable time stays empty rather than becoming the 1970 epoch, and the
            # stored value is kept so it is not lost.
            raw_time = row.get(column)
            time, unreadable = self._time_or_unreadable(raw_time)
            if unreadable is not None:
                log.warning(f' - Top Sites row for {row.get("url")}: could not read {column} {raw_time!r}')
            return time, unreadable

        last_updated, unreadable_last_updated = read_time('last_updated')
        last_forced, unreadable_last_forced = read_time('last_forced')
        # Only v3 has the column. In it, -1 is the rank of forced URLs and no others.
        forced = 'last_forced' in row and row.get('url_rank') == -1

        def item(**time):
            top_site = Chrome.TopSiteItem(
                self.profile_path, row.get('url'), row.get('title'), row.get('url_rank'),
                redirects=redirects, forced=forced, unreadable_last_updated=unreadable_last_updated,
                unreadable_last_forced=unreadable_last_forced, **time)
            top_site.source_item = source_item
            return top_site

        items = [item(last_updated=last_updated)]
        if last_forced is not None:
            items.append(item(last_forced=last_forced))
        return items

    # Where Preferences keeps the "My shortcuts" tiles: desktop, then Android and iOS.
    # Source: components/ntp_tiles/pref_names.h.
    NTP_CUSTOM_LINK_PREFS = (('custom_links', 'list'), ('custom_links_mobile', 'list'))

    def get_ntp_custom_links(self, path, preferences_file):
        """Parse the user-managed ("My shortcuts") New Tab Page tiles from Preferences.

        The first time the user changes a tile (edits, adds or removes one), Chrome copies
        the most-visited tiles shown at that moment into this list with isMostVisited true.
        Removing a tile is enough, so a list of only true tiles can mean the user deleted
        one tile and did nothing else. A tile the user adds or edits has isMostVisited
        false; dragging a tile does not change the flag. Deleting history later removes
        only isMostVisited tiles whose URL was deleted (all of them for "all time"), so a
        surviving false tile is one the user chose. The list is a synced pref, so it can
        have been set on another device signed in to the same account. There are no times.
        list_index is the tile's 0-based index in the list. Chrome reads a missing
        isMostVisited as false; here it is left empty, since the file does not say. A list
        or entry of the wrong JSON type is counted as unparsed and costs only itself.

        Switching the New Tab Page to "Most visited sites" keeps the list and only sets
        ntp.custom_links_visible to false; switching back shows the same list again. So a
        list can exist that the user does not currently see. In testing, removing a tile
        also set ntp.shortcuts_auto_removal_disabled to true. Both prefs describe the
        desktop New Tab Page, so they are kept on the custom_links.list rows only.

        Source: components/ntp_tiles/custom_links_manager_impl.cc (Initialize, AddLinkTo,
        UpdateLink, OnHistoryDeletions), custom_links_store.cc. The lifecycle above
        (list created on the first change, kept when hidden) was observed on Chrome 158 on
        macOS, December 2026; older versions created the list when the user picked
        "My shortcuts" and cleared it when they switched away.
        """
        results = []
        log.info(f'New Tab Page custom links from {preferences_file}:')
        source_item = utils.relpath(os.path.join(path, preferences_file), self.profile_path)

        try:
            with open(os.path.join(path, preferences_file), encoding='utf-8', errors='replace') as f:
                prefs = json.load(f)
        except (OSError, ValueError) as e:
            log.error(f' - Error reading {preferences_file}: {e}')
            utils.note_open_failure(self, path, preferences_file, str(e))
            return None

        if not isinstance(prefs, dict):
            log.error(f' - Error reading {preferences_file}: not a JSON object')
            utils.note_open_failure(self, path, preferences_file, 'not a JSON object')
            return None

        def as_text(value):
            # A URL or title of another JSON type is shown as its JSON text, so the row
            # is kept and every output can write it.
            if value is None:
                return None
            if not isinstance(value, str):
                return json.dumps(value)
            # A \ud800-style escape for half a surrogate pair decodes to a string that
            # UTF-8 cannot encode, which would fail the XLSX and SQLite outputs. It is
            # shown as the escape written in the file instead.
            try:
                value.encode('utf-8')
            except UnicodeEncodeError:
                return value.encode('utf-8', 'backslashreplace').decode('utf-8')
            return value

        unparsed = ParseFailures('NTP Custom Links')
        ntp = prefs.get('ntp') if isinstance(prefs.get('ntp'), dict) else {}

        for group, key in self.NTP_CUSTOM_LINK_PREFS:
            # A wrong type at any level costs only that list.
            # A missing pref is skipped; one present as null is the wrong type.
            if group not in prefs:
                continue
            container = prefs[group]
            if not isinstance(container, dict):
                unparsed.source(group, f'not an object ({type(container).__name__})')
                continue
            if key not in container:
                continue
            links = container[key]
            if not isinstance(links, list):
                unparsed.source(f'{group}.{key}', f'not a list ({type(links).__name__})')
                continue
            pref_name = f'{group}.{key}'
            # The ntp.* prefs describe the desktop New Tab Page only.
            desktop_prefs = {}
            if group == 'custom_links':
                desktop_prefs = {
                    'custom_links_visible': ntp.get('custom_links_visible'),
                    'shortcuts_auto_removal_disabled': ntp.get('shortcuts_auto_removal_disabled')}
            for list_index, link in enumerate(links):
                if not isinstance(link, dict):
                    unparsed.record(f'{pref_name} entry {list_index}', f'not an object ({json.dumps(link)})')
                    continue
                item = Chrome.NtpCustomLinkItem(
                    self.profile_path, as_text(link.get('url')), as_text(link.get('title')), list_index,
                    link.get('isMostVisited'), pref_name, **desktop_prefs)
                item.source_item = source_item
                results.append(item)

        self.parsed_artifacts.extend(results)
        return unparsed.result(len(results))

    def get_local_storage(self, path, dir_name):
        results = []
        unparsed = ParseFailures('Local Storage')

        # Grab file list of 'Local Storage' directory
        ls_path = os.path.join(path, dir_name)
        log.info('Local Storage:')
        log.info(f' - Reading from {ls_path}')

        if not os.path.isdir(ls_path):
            log.error(f' - {ls_path} is not a directory')
            return None

        local_storage_listing = os.listdir(ls_path)
        log.debug(f' - {len(local_storage_listing)} files in Local Storage directory')
        # Legacy per-origin .localstorage SQLite files only; the modern leveldb
        # directory is counted separately below. Conflating the two reported
        # "N items from 0 files" on every modern profile, because everything had
        # come from leveldb and nothing had come from a legacy file.
        filtered_listing = []

        # Chrome v61+ used leveldb for LocalStorage, but kept old SQLite .localstorage files if upgraded.
        if 'leveldb' in local_storage_listing:
            log.debug(' - Found "leveldb" directory; reading Local Storage LevelDB records')
            ls_ldb_path = os.path.join(ls_path, 'leveldb')
            ls_ldb_records = utils.get_ldb_records(ls_ldb_path, unparsed)
            log.debug(f' - Reading {len(ls_ldb_records)} Local Storage raw LevelDB records; beginning parsing')
            for record in ls_ldb_records:
                ls_item = self.parse_ls_ldb_record(record)
                if ls_item and ls_item.get('record_type') == 'entry':
                    results.append(Chrome.LocalStorageItem(
                        self.profile_path, ls_item['origin'], ls_item['key'], ls_item['value'],
                        ls_item['seq'], ls_item['state'], str(ls_item['origin_file'])))

        # Everything gathered so far came from the leveldb directory; anything added
        # after this point came from a legacy .localstorage file.
        leveldb_item_count = len(results)

        # Chrome v60 and earlier used a SQLite file (with a .localstorage file ext) for each origin
        for ls_file in local_storage_listing:
            if ls_file.startswith(('ftp', 'http', 'file', 'chrome-extension')) and ls_file.endswith('.localstorage'):
                filtered_listing.append(ls_file)
                ls_file_path = os.path.join(ls_path, ls_file)
                ls_created = os.stat(ls_file_path).st_ctime

                conn = None
                try:
                    # Copy and connect to copy of the Local Storage SQLite DB
                    conn = utils.open_sqlite_db(self, ls_path, ls_file)
                    if not conn:
                        unparsed.source(ls_file_path, self.describe_open_failure())
                        continue
                    cursor = conn.cursor()

                    cursor.execute('SELECT key,value,rowid FROM ItemTable')
                    for row in cursor:
                        try:
                            printable_value = row.get('value', b'').decode('utf-16')
                        except:
                            printable_value = repr(row.get('value'))

                        results.append(Chrome.LocalStorageItem(
                            profile=self.profile_path, origin=ls_file[:-13], key=row.get('key', ''),
                            value=printable_value, seq=row.get('rowid', 0), state='Live',
                            last_modified=utils.to_datetime(ls_created, self.timezone),
                            source_path=os.path.join(ls_path, ls_file)))

                except Exception as e:
                    unparsed.source(ls_file_path, f'key/values unreadable ({e})')
                finally:
                    if conn is not None:
                        conn.close()

        # Name where the records actually came from. A modern profile has only the
        # leveldb directory, an upgraded one can have both, and saying "from N files"
        # for either was wrong or meaningless.
        legacy_item_count = len(results) - leveldb_item_count
        has_leveldb = 'leveldb' in local_storage_listing
        # The driver logs the total, so only say what that doesn't already cover: which
        # of the two storage generations the records came from, when that is not the
        # ordinary "everything came from leveldb".
        if has_leveldb and filtered_listing:
            plural = 's' if len(filtered_listing) != 1 else ''
            log.info(f' - {leveldb_item_count} item(s) from the leveldb directory and '
                     f'{legacy_item_count} from {len(filtered_listing)} legacy '
                     f'.localstorage file{plural}')
        elif filtered_listing:
            plural = 's' if len(filtered_listing) != 1 else ''
            log.info(f' - All items came from {len(filtered_listing)} legacy '
                     f'.localstorage file{plural} (no leveldb directory)')
        elif not has_leveldb:
            log.info(' - No leveldb directory or legacy .localstorage files found')

        self.parsed_storage.extend(results)
        return unparsed.result(len(results))

    # A SNSS LastActiveTime below this is base::TimeTicks, not a wall-clock time.
    # Chrome originally wrote this field as base::TimeTicks -- microseconds from an
    # arbitrary origin (in practice, boot) -- and later switched to base::Time, the usual
    # Webkit microseconds since 1601. The two are four orders of magnitude apart: ticks
    # top out around a few weeks of uptime (the largest seen was ~12 days), while any
    # real base::Time is >1.3e16. Across a 71-profile corpus no value fell between them
    # and no single profile mixed the two, so magnitude identifies the encoding.
    SESSION_LAST_ACTIVE_WALL_CLOCK_MIN = 1_000_000_000_000_000

    @classmethod
    def interpret_last_active_time(cls, active_time, timezone):
        """Read a SNSS LastActiveTime value, returning (timestamp, note).

        Reading the tick form as a date is what produced impossible tab-last-active
        timestamps (1971, 1973, 2585) and outright conversion failures. Ticks order tab
        activity within a single boot and carry no date at all, so none is invented for
        them; the raw value is reported instead, and the row sorts to the end of the
        Timeline with the other un-timestamped artifacts.
        """
        if active_time >= cls.SESSION_LAST_ACTIVE_WALL_CLOCK_MIN:
            # base::Time -- a genuine wall-clock timestamp.
            parsed_time = utils.to_datetime(active_time, timezone, none_on_failure=True)
            if parsed_time is not None:
                return parsed_time, None
            return None, f'unparsed timestamp value: {active_time}'

        elapsed = datetime.timedelta(microseconds=abs(active_time))
        return None, (f'monotonic tick value {active_time} ({elapsed} from the tick '
                      f'origin); orders tab activity within a session, not a '
                      f'wall-clock time')

    # Where Chrome kept its sessions before version 86 moved them to a Sessions folder: beside
    # the other files of the profile. "App" is for installed web apps. True for a session
    # file, False for a tab restore one.
    PROFILE_SESSION_FILES = {
        'Current Session': True, 'Last Session': True, 'Current Tabs': False, 'Last Tabs': False,
        'Current App Session': True, 'Last App Session': True}

    def get_sessions(self, path, dir_name):
        """The open and closed windows, tabs and their history, from the Sessions folder."""
        unparsed = ParseFailures('Sessions')
        sessions_path = os.path.join(path, dir_name)
        log.info('Sessions (SNSS):')
        log.info(f' - Reading from {sessions_path}')

        if not os.path.isdir(sessions_path):
            log.error(f' - {sessions_path} is not a directory')
            return None

        files = [(os.path.join(sessions_path, name), name.startswith('Session_'))
                 for name in sorted(os.listdir(sessions_path)) if name.startswith(('Session_', 'Tabs_'))]
        results, self.session_structure, duplicates = self._read_session_files(files, unparsed)
        self._log_duplicate_navigations(duplicates)
        self.parsed_artifacts.extend(results)
        return unparsed.result(len(results))

    def get_profile_sessions(self, path, file_names):
        """The same, from the session files an older Chrome kept in the profile itself.

        They are read one at a time: Chrome then gave out window and tab IDs from 1 in every
        run, so the same ID in two of them is not the same tab.
        """
        results = []
        unparsed = ParseFailures('Sessions in the profile')
        log.info('Sessions in the profile (SNSS):')
        duplicates = 0
        self.profile_session_structures = []
        for name in file_names:
            outside = utils.outside_link(os.path.join(path, name), self.evidence_roots)
            if outside:
                unparsed.source(name, utils.describe_outside_link(*outside))
                continue
            if not os.path.isfile(os.path.join(path, name)):
                # Opening a named pipe would wait forever for something to write to it.
                unparsed.source(name, 'not a regular file, so it was not read')
                continue
            log.info(f' - Reading from {os.path.join(path, name)}')
            rows, structure, duplicates_here = self._read_session_files(
                [(os.path.join(path, name), self.PROFILE_SESSION_FILES[name])], unparsed)
            results.extend(rows)
            duplicates += duplicates_here
            if structure['windows']:
                self.profile_session_structures.append({**structure, 'source_file': name})
        self._log_duplicate_navigations(duplicates)
        self.parsed_artifacts.extend(results)
        return unparsed.result(len(results))

    @staticmethod
    def _log_duplicate_navigations(duplicates):
        # Collapsed duplicates are reported, not just silently dropped: without the
        # number there is no way to tell a session with few navigations from one whose
        # rows were mostly merged. (Firefox's sessionstore parser reports the same way.)
        if duplicates:
            log.info(f' - Collapsed {duplicates} duplicate navigation '
                     f'entr{"ies" if duplicates != 1 else "y"} '
                     f'(same URL, title, timestamp, tab and index)')

    def _read_session_files(self, files, unparsed):
        """Read SNSS files whose window and tab IDs belong together.

        files is a list of (path, whether it is a session file rather than a tab restore
        one). Returns the rows, the windows and tabs for the Sessions sheet, and how many
        duplicate navigation entries were left out.
        """
        results = []

        from pyhindsight.lib.ccl_chromium_reader.ccl_chromium_snss2 import SnssFile, SnssFileType, NavigationEntry
        from pyhindsight.lib.ccl_chromium_reader.serialization_formats.ccl_easy_chromium_pickle import \
            EasyPickleException
        from pyhindsight.lib.ccl_chromium_reader.serialization_formats.ccl_easy_chromium_pickle import EasyPickleIterator
        from pyhindsight.lib.page_state import parse_page_state

        # Session file command IDs (SessionRestoreIdType)
        SESSION_TAB_CLOSED = 16
        SESSION_WINDOW_CLOSED = 17
        SESSION_LAST_ACTIVE_TIME = 21

        # Tab restore file command IDs (TabRestoreIdType)
        TAB_SELECTED_NAV_IN_TAB = 4
        TAB_WINDOW = 9

        WINDOW_SHOW_STATES = {1: 'Normal', 2: 'Minimized', 3: 'Maximized', 5: 'Fullscreen'}
        # SessionWindow::WindowType in components/sessions/core/session_types.h
        WINDOW_TYPES = {0: 'Normal', 1: 'Popup', 2: 'App', 3: 'DevTools', 4: 'App Popup', 5: 'Custom Tab'}

        # Session structure: maps built from structural commands (session files only)
        # These are used to enrich NavigationEntry and timestamped event records
        session_tabs = {}      # tab_id -> {window_id, index, pinned, selected_nav_index, group_token, ...}
        session_windows = {}   # window_id -> {type, bounds, show_state, selected_tab_index, ...}
        session_tab_groups = {}  # group_token -> {title, color, collapsed}
        session_active_window = None

        # Structural pass: read raw commands from session files to build tab/window metadata
        for file_path, is_session_file in files:
            if not is_session_file:
                continue
            filename = os.path.basename(file_path)
            try:
                with open(file_path, 'rb') as f:
                    f.read(8)  # skip header
                    while True:
                        length_raw = f.read(2)
                        if not length_raw or len(length_raw) < 2:
                            if length_raw:
                                unparsed.source(filename, 'truncated: incomplete command '
                                                        'length at end of file')
                            break
                        length = struct.unpack('<H', length_raw)[0]
                        data = f.read(length)
                        if len(data) < length:
                            unparsed.source(filename, f'truncated: command needs {length} '
                                                    f'bytes, {len(data)} available; '
                                                    f'remaining commands not read')
                            break
                        cmd_id = data[0]
                        p = data[1:]

                        if cmd_id == 0 and len(p) >= 8:      # SetTabWindow: window_id, tab_id
                            window_id = struct.unpack('<I', p[0:4])[0]
                            tab_id = struct.unpack('<I', p[4:8])[0]
                            tab = session_tabs.setdefault(tab_id, {})
                            tab['window_id'] = window_id
                            # A tab placed in a window is open, whatever was said of it before.
                            tab.pop('closed', None)
                            # So is the window it was placed in.
                            win = session_windows.setdefault(window_id, {})
                            win.pop('closed', None)
                            win.pop('closed_at', None)

                        elif cmd_id == 2 and len(p) >= 8:    # SetTabIndexInWindow: tab_id, index
                            tab_id = struct.unpack('<I', p[0:4])[0]
                            session_tabs.setdefault(tab_id, {})['index'] = struct.unpack('<i', p[4:8])[0]

                        elif cmd_id == 7 and len(p) >= 8:    # SetSelectedNavigationIndex: tab_id, index
                            tab_id = struct.unpack('<I', p[0:4])[0]
                            session_tabs.setdefault(tab_id, {})['selected_nav_index'] = struct.unpack('<i', p[4:8])[0]

                        elif cmd_id == 8 and len(p) >= 8:    # SetSelectedTabInIndex: window_id, index
                            window_id = struct.unpack('<I', p[0:4])[0]
                            session_windows.setdefault(window_id, {})['selected_tab_index'] = struct.unpack('<i', p[4:8])[0]

                        elif cmd_id == 9 and len(p) >= 8:    # SetWindowType: window_id, type
                            window_id = struct.unpack('<I', p[0:4])[0]
                            session_windows.setdefault(window_id, {})['type'] = WINDOW_TYPES.get(
                                struct.unpack('<i', p[4:8])[0], str(struct.unpack('<i', p[4:8])[0]))

                        elif cmd_id == 12 and len(p) >= 8:   # SetPinnedState: tab_id, pinned
                            tab_id = struct.unpack('<I', p[0:4])[0]
                            session_tabs.setdefault(tab_id, {})['pinned'] = struct.unpack('<I', p[4:8])[0] != 0

                        elif cmd_id == 13:                    # SetExtensionAppID (pickle): tab_id, extension_id
                            try:
                                with EasyPickleIterator(p) as pk:
                                    tab_id = pk.read_int32()
                                    ext_id = pk.read_string()
                                    session_tabs.setdefault(tab_id, {})['extension_app_id'] = ext_id
                            except Exception:
                                pass

                        elif cmd_id == 14 and len(p) >= 24:   # SetWindowBounds3: window_id, x, y, w, h, show_state
                            window_id = struct.unpack('<I', p[0:4])[0]
                            x, y, w, h, state = struct.unpack('<iiiii', p[4:24])
                            win = session_windows.setdefault(window_id, {})
                            win['bounds'] = f'{w}x{h} at ({x},{y})'
                            win['rect'] = {'x': x, 'y': y, 'width': w, 'height': h}
                            win['show_state'] = WINDOW_SHOW_STATES.get(state, str(state))

                        elif cmd_id == 15:                    # SetWindowAppName (pickle): window_id, app_name
                            try:
                                with EasyPickleIterator(p) as pk:
                                    window_id = pk.read_int32()
                                    session_windows.setdefault(window_id, {})['app_name'] = pk.read_string()
                            except Exception:
                                pass

                        elif cmd_id == 16 and len(p) >= 4:    # TabClosed: tab_id, close_time
                            # The tab is gone from its window. It stays in session_tabs, marked,
                            # so its "tab closed" and navigation rows can still name the window;
                            # the window listings leave it out. Chrome does not renumber the
                            # remaining tabs here, it sends SetTabIndexInWindow for them, so a
                            # closed tab left in would share an index with an open one.
                            tab_id = struct.unpack('<I', p[0:4])[0]
                            if tab_id in session_tabs:
                                session_tabs[tab_id]['closed'] = True

                        elif cmd_id == 17 and len(p) >= 16:   # WindowClosed: window_id, close_time
                            # Written after a TabClosed for each of the window's tabs. Chrome
                            # holds it back for its last window, so that the session can be
                            # restored: a window with only closed tabs may not have one.
                            window_id = struct.unpack('<I', p[0:4])[0]
                            close_time = struct.unpack('<q', p[8:16])[0]
                            if window_id in session_windows:
                                session_windows[window_id]['closed'] = True
                                session_windows[window_id]['closed_at'] = utils.to_datetime(
                                    close_time, self.timezone, none_on_failure=True,
                                    unit='webkit_us') if close_time else None

                        elif cmd_id == 20 and len(p) >= 4:    # SetActiveWindow: window_id
                            session_active_window = struct.unpack('<I', p[0:4])[0]

                        elif cmd_id == 25 and len(p) >= 21:   # SetTabGroup: tab_id, group_token_hi, group_token_lo, has_group
                            tab_id = struct.unpack('<I', p[0:4])[0]
                            ghi = struct.unpack('<Q', p[4:12])[0]
                            glo = struct.unpack('<Q', p[12:20])[0]
                            has_group = p[20] != 0
                            if has_group:
                                session_tabs.setdefault(tab_id, {})['group_token'] = f'{ghi:016x}{glo:016x}'
                            else:
                                session_tabs.setdefault(tab_id, {}).pop('group_token', None)

                        elif cmd_id == 27:                    # SetTabGroupMetadata2 (pickle)
                            try:
                                with EasyPickleIterator(p) as pk:
                                    ghi = pk.read_uint64()
                                    glo = pk.read_uint64()
                                    title = pk.read_string16()
                                    color = pk.read_uint32()
                                    collapsed = pk.read_bool()
                                    token = f'{ghi:016x}{glo:016x}'
                                    session_tab_groups[token] = {'title': title, 'color': color, 'collapsed': collapsed}
                            except Exception:
                                pass

                        elif cmd_id == 29:                    # SetTabUserAgentOverride2 (pickle)
                            try:
                                with EasyPickleIterator(p) as pk:
                                    tab_id = pk.read_int32()
                                    ua = pk.read_string()
                                    if ua:
                                        session_tabs.setdefault(tab_id, {})['user_agent_override'] = ua
                            except Exception:
                                pass

            except Exception as e:
                unparsed.source(filename, f'structural commands unreadable ({e})')

        # Older Chromes start their IDs again at 1 in each run, so a window closed in one
        # file can share its ID with another file's window, whose tabs are still open. Both
        # are one window here, and it isn't closed while it has open tabs.
        windows_with_open_tabs = {t.get('window_id') for t in session_tabs.values() if not t.get('closed')}
        for window_id, win in session_windows.items():
            if window_id in windows_with_open_tabs:
                win.pop('closed', None)
                win.pop('closed_at', None)

        closed_tabs = sum(1 for t in session_tabs.values() if t.get('closed'))
        closed_windows = sum(1 for w in session_windows.values() if w.get('closed'))
        log.info(f' - Session structure: {len(session_windows)} windows ({closed_windows} closed), '
                 f'{len(session_tabs) - closed_tabs} open tabs ({closed_tabs} closed), '
                 f'{len(session_tab_groups)} tab groups')

        def get_tab_context(tab_id):
            """Build a list of context strings for a tab from the session structure.
            Window ID and Tab ID are excluded since they have dedicated columns."""
            parts = []
            tab = session_tabs.get(tab_id)
            if not tab:
                return parts

            if tab.get('index') is not None:
                sel = session_windows.get(tab.get('window_id'), {}).get('selected_tab_index')
                tab_desc = f'Tab Index: {tab["index"]}'
                if tab.get('closed'):
                    tab_desc += ' [Closed]'
                elif sel is not None and sel == tab['index']:
                    tab_desc += ' [Selected]'
                parts.append(tab_desc)

            if tab.get('pinned'):
                parts.append('Pinned')

            group_token = tab.get('group_token')
            if group_token and group_token in session_tab_groups:
                group = session_tab_groups[group_token]
                parts.append(f'Tab Group: {group["title"]}')

            if tab.get('extension_app_id'):
                parts.append(f'Extension: {tab["extension_app_id"]}')

            if tab.get('user_agent_override'):
                parts.append(f'UA Override: {tab["user_agent_override"]}')

            return parts

        # Track exact duplicates across all session files; key is all meaningful content fields
        seen_nav_entries = set()
        duplicate_nav_entries = 0

        for file_path, is_session_file in files:
            file_type = SnssFileType.Session if is_session_file else SnssFileType.Tab
            nav_row_type = 'session (navigation)' if is_session_file else 'session (tab navigation)'
            filename = os.path.basename(file_path)
            source_item = utils.relpath(file_path, self.profile_path)

            # Pass 1: Use CCL to parse NavigationEntry commands
            try:
                with open(file_path, 'rb') as f:
                    snss_file = SnssFile(file_type, f)
                    for command in snss_file.iter_session_commands():
                        if not isinstance(command, NavigationEntry):
                            continue

                        # A time of 0, read as 1601, is one Chrome never set.
                        if command.timestamp and command.timestamp.year > 1601:
                            timestamp = command.timestamp.replace(tzinfo=datetime.timezone.utc)
                            timestamp = utils.to_datetime(timestamp, self.timezone)
                        else:
                            timestamp = None

                        # Build value parts in order: nav index, tab context, short fields, then long URL fields
                        value_parts = []
                        url_parts = []  # long URL-based fields go last

                        # 1. Navigation index (back/forward position in tab)
                        if command.index is not None:
                            sel_nav = session_tabs.get(command.session_id, {}).get('selected_nav_index')
                            nav_desc = f'Nav Index: {command.index}'
                            if sel_nav is not None and sel_nav == command.index:
                                nav_desc += ' [Current]'
                            value_parts.append(nav_desc)

                        # 2. Tab context (tab index, pinned, group, extension, UA)
                        if command.session_id is not None:
                            value_parts.extend(get_tab_context(command.session_id))

                        # 3. Short fields
                        if command.has_post_data:
                            value_parts.append(f'Has POST Data: {command.has_post_data}')

                        # 4. Parse PageState for form data, POST bodies, iframes, etc.
                        parsed_ps = None
                        if command.page_state_raw:
                            try:
                                parsed_ps = parse_page_state(command.page_state_raw)
                                if parsed_ps and parsed_ps.top_frame:
                                    tf = parsed_ps.top_frame
                                    if tf.form_elements:
                                        form_items = []
                                        for fe in tf.form_elements:
                                            if not fe.values or not any(v.strip() for v in fe.values):
                                                continue  # skip fields with no meaningful values
                                            label = fe.name or '(unnamed)'
                                            # Every value of every element, in full: a
                                            # multi-value field (multi-select, repeated
                                            # input) previously reported only its first.
                                            values = ', '.join(v for v in fe.values if v.strip())
                                            form_items.append(f'{label} [{fe.type}]: {values}')
                                        if form_items:
                                            value_parts.append(f'Form Data: {"; ".join(form_items)}')
                                    if tf.http_body and tf.http_body.elements:
                                        body_parts = []
                                        for el in tf.http_body.elements:
                                            if el.element_type == 0 and el.data:
                                                body_parts.append(f'POST({len(el.data)} bytes)')
                                            elif el.element_type == 1 and el.file_path:
                                                body_parts.append(f'File: {el.file_path}')
                                        if body_parts:
                                            value_parts.append(f'HTTP Body: {"; ".join(body_parts)}')
                                        if tf.http_body.contains_passwords:
                                            value_parts.append('Contains Passwords: True')
                                    if tf.children:
                                        value_parts.append(f'Iframes: {len(tf.children)}')
                                    if tf.initiator_origin:
                                        value_parts.append(f'Initiator: {tf.initiator_origin}')
                                if parsed_ps.referenced_files:
                                    ref_files = [f for f in parsed_ps.referenced_files if f]
                                    if ref_files:
                                        value_parts.append(f'Referenced Files: {"; ".join(ref_files)}')
                            except Exception as e:
                                log.debug(f' - Error parsing PageState for {command.url[:50]}: {e}')

                        # 5. Long URL fields at the end
                        if command.referrer_url:
                            url_parts.append(f'Referrer: {command.referrer_url}')
                        if command.original_request_url:
                            url_parts.append(f'Original URL: {command.original_request_url}')

                        value_parts.extend(url_parts)

                        item = Chrome.SessionItem(
                            self.profile_path,
                            url=command.url,
                            title=command.title,
                            timestamp=timestamp,
                            session_id=command.session_id,
                            nav_index=command.index,
                            transition_type_raw=command.transition_type.value,
                            referrer_url=command.referrer_url,
                            original_request_url=command.original_request_url,
                            http_status=command.http_status,
                            has_post_data=command.has_post_data,
                            source_path=file_path,
                            page_state=parsed_ps)
                        item.row_type = nav_row_type
                        item.value = ' | '.join(value_parts)
                        item.decode_transition(self.version)
                        item.source_item = source_item

                        dedup_key = (
                            command.url,
                            command.title,
                            timestamp,
                            command.session_id,
                            command.index,
                            command.transition_type.value,
                            command.referrer_url,
                            command.original_request_url,
                            command.http_status,
                            command.has_post_data,
                        )
                        if dedup_key in seen_nav_entries:
                            # The same navigation entry appears in more than one SNSS
                            # command, so collapsing is correct -- but how many rows were
                            # collapsed has to be visible, the way Firefox reports it.
                            duplicate_nav_entries += 1
                            continue
                        seen_nav_entries.add(dedup_key)

                        results.append(item)

            except Exception as e:
                unparsed.source(filename, f'NavigationEntry pass failed ({e})')

            # Pass 2: Read raw SNSS commands for timestamped events CCL doesn't parse
            try:
                with open(file_path, 'rb') as f:
                    f.read(8)  # skip SNSS header
                    while True:
                        length_raw = f.read(2)
                        if not length_raw or len(length_raw) < 2:
                            if length_raw:
                                unparsed.source(filename, 'truncated: incomplete command '
                                                        'length at end of file')
                            break
                        length = struct.unpack('<H', length_raw)[0]
                        data = f.read(length)
                        if len(data) < length:
                            unparsed.source(filename, f'truncated: command needs {length} '
                                                    f'bytes, {len(data)} available; '
                                                    f'remaining commands not read')
                            break

                        cmd_id = data[0]
                        payload = data[1:]

                        if file_type == SnssFileType.Session:
                            # TabClosed (16): uint32 tab_id + pad(4) + int64 close_time
                            if cmd_id == SESSION_TAB_CLOSED and len(payload) >= 16:
                                tab_id = struct.unpack('<I', payload[0:4])[0]
                                close_time = struct.unpack('<q', payload[8:16])[0]
                                if close_time == 0:
                                    continue
                                item = Chrome.SessionItem(
                                    self.profile_path, url='', title='',
                                    timestamp=utils.to_datetime(close_time, self.timezone), session_id=tab_id,
                                    source_path=file_path)
                                item.row_type = 'session (tab closed)'
                                item.source_item = source_item
                                results.append(item)

                            # WindowClosed (17): uint32 window_id + pad(4) + int64 close_time
                            elif cmd_id == SESSION_WINDOW_CLOSED and len(payload) >= 16:
                                window_id = struct.unpack('<I', payload[0:4])[0]
                                close_time = struct.unpack('<q', payload[8:16])[0]
                                if close_time == 0:
                                    continue
                                item = Chrome.SessionItem(
                                    self.profile_path, url='', title='',
                                    timestamp=utils.to_datetime(close_time, self.timezone, unit='webkit_us'),
                                    source_path=file_path)
                                item.row_type = 'session (window closed)'
                                # For window events, session_id holds the window_id
                                item.session_id = window_id
                                item.source_item = source_item
                                results.append(item)

                            # LastActiveTime (21): uint32 tab_id + pad(4) + int64 last_active_time
                            elif cmd_id == SESSION_LAST_ACTIVE_TIME and len(payload) >= 16:
                                tab_id = struct.unpack('<I', payload[0:4])[0]
                                active_time = struct.unpack('<q', payload[8:16])[0]
                                if active_time == 0:
                                    continue
                                parsed_time, note = self.interpret_last_active_time(
                                    active_time, self.timezone)
                                item = Chrome.SessionItem(
                                    self.profile_path, url='', title='',
                                    timestamp=parsed_time, session_id=tab_id,
                                    source_path=file_path)
                                item.row_type = 'session (tab last active)'
                                if note:
                                    # Keep the raw value: the row still ties a tab to a
                                    # last-active record, and the Window/Tab IDs point at
                                    # that tab on the Sessions sheet.
                                    item.value = note
                                item.source_item = source_item
                                results.append(item)

                        elif file_type == SnssFileType.Tab:
                            # SelectedNavigationInTab (4): uint32 tab_id + int32 index + int64 timestamp
                            if cmd_id == TAB_SELECTED_NAV_IN_TAB and len(payload) >= 16:
                                tab_id = struct.unpack('<I', payload[0:4])[0]
                                nav_index = struct.unpack('<i', payload[4:8])[0]
                                close_time = struct.unpack('<q', payload[8:16])[0]
                                if close_time == 0:
                                    continue
                                item = Chrome.SessionItem(
                                    self.profile_path, url='', title='',
                                    timestamp=utils.to_datetime(close_time, self.timezone), session_id=tab_id,
                                    nav_index=nav_index, source_path=file_path)
                                item.row_type = 'session (closed tab)'
                                item.value = f'Navigation Index: {nav_index}'
                                item.source_item = source_item
                                results.append(item)

                            # Window (9): Pickle with window metadata + close timestamp
                            elif cmd_id == TAB_WINDOW and len(payload) >= 8:
                                try:
                                    with EasyPickleIterator(payload) as p:
                                        window_id = p.read_int32()
                                        selected_tab = p.read_int32()
                                        num_tabs = p.read_int32()
                                        close_time = p.read_int64()
                                        x = p.read_int32()
                                        y = p.read_int32()
                                        w = p.read_int32()
                                        h = p.read_int32()
                                        show_state = p.read_int32()
                                        workspace = p.read_string()
                                        try:
                                            win_type = p.read_int32()
                                        except EasyPickleException:
                                            win_type = None  # Chrome 104 added it

                                    if close_time == 0:
                                        continue

                                    show_state_str = WINDOW_SHOW_STATES.get(show_state, str(show_state))
                                    win_type_str = None if win_type is None else WINDOW_TYPES.get(
                                        win_type, str(win_type))

                                    value_parts = [
                                        f'Tabs: {num_tabs}',
                                        f'Selected Tab: {selected_tab}',
                                        f'Bounds: {w}x{h} at ({x},{y})',
                                        f'State: {show_state_str}',
                                    ]
                                    if win_type_str is not None:
                                        value_parts.append(f'Type: {win_type_str}')

                                    item = Chrome.SessionItem(
                                        self.profile_path, url='', title='',
                                        timestamp=utils.to_datetime(close_time, self.timezone), source_path=file_path)
                                    # For window events, store window_id as session_id for the Window ID column
                                    item.session_id = window_id
                                    item.row_type = 'session (closed window)'
                                    item.value = ' | '.join(value_parts)
                                    # The same facts as fields, so JSONL readers need not parse value.
                                    item.window_rect = {'x': x, 'y': y, 'width': w, 'height': h}
                                    item.window_state = show_state_str
                                    item.window_type = win_type_str
                                    item.window_tab_count = num_tabs
                                    item.source_item = source_item
                                    results.append(item)
                                except Exception as e:
                                    unparsed.record(f'{filename} closed window at {f.tell()}', str(e))

            except Exception as e:
                unparsed.source(filename, f'raw command pass failed ({e})')

        # Give every session row its window. Window rows already carry it in session_id;
        # tab rows look theirs up, as the Sessions sheet does, so a JSONL reader can place
        # a tab in its window without the session structure.
        for item in results:
            if 'window' in getattr(item, 'row_type', ''):
                item.window_id = item.session_id
            elif item.session_id is not None:
                window_id = session_tabs.get(item.session_id, {}).get('window_id')
                if window_id is not None:
                    item.window_id = window_id

        # Build tab navigation stacks from NavigationEntry results
        # tab_nav_stacks: tab_id -> {nav_index: (url, title, timestamp)} (latest entry per index)
        tab_nav_stacks = {}
        for item in results:
            if item.session_id is not None and item.url and item.nav_index is not None \
                    and 'navigation' in getattr(item, 'row_type', ''):
                stack = tab_nav_stacks.setdefault(item.session_id, {})
                # Keep the latest entry for each nav_index (by timestamp). One with no time
                # is still a page in the tab, but gives way to one that has a time.
                existing = stack.get(item.nav_index)
                if existing is None or (item.timestamp is not None and (
                        existing[2] is None or utc_instant(item.timestamp) > utc_instant(existing[2]))):
                    stack[item.nav_index] = (item.url, item.title or '', item.timestamp)

        # Derive current URL per tab from selected_nav_index
        tab_current_urls = {}
        for tab_id, stack in tab_nav_stacks.items():
            sel = session_tabs.get(tab_id, {}).get('selected_nav_index')
            if sel is not None and sel in stack:
                tab_current_urls[tab_id] = (stack[sel][0], stack[sel][1])
            elif stack:
                # Fallback: use the highest index
                max_idx = max(stack.keys())
                tab_current_urls[tab_id] = (stack[max_idx][0], stack[max_idx][1])

        # The session structure for the Sessions sheet and the JSONL window records
        structure = {
            'browser': 'Chrome',
            'windows': session_windows,
            'tabs': session_tabs,
            'tab_groups': session_tab_groups,
            'active_window': session_active_window,
            'tab_current_urls': tab_current_urls,
            'tab_nav_stacks': tab_nav_stacks,
        }
        return results, structure, duplicate_nav_entries

    def get_session_storage(self, path, dir_name):
        results = []

        # Grab file list of 'Session Storage' directory
        ss_path = os.path.join(path, dir_name)
        log.info('Session Storage:')
        log.info(f' - Reading from {ss_path}')
        log.info(f' - Using ccl_chromium_sessionstorage v{ccl_chromium_reader.ccl_chromium_sessionstorage.__version__} (ccl_chromium_reader {CCL_CHROMIUM_READER_COMMIT[:12]})')

        if not os.path.isdir(ss_path):
            log.error(f' - {ss_path} is not a directory')
            return None

        session_storage_listing = os.listdir(ss_path)
        log.debug(f' - {len(session_storage_listing)} files in Session Storage directory')

        ss_ldb_records = None

        try:
            ss_ldb_records = ccl_chromium_reader.ccl_chromium_sessionstorage.SessionStoreDb(pathlib.Path(ss_path))
        except Exception as e:
            # The reader raises a range of errors on corrupt/truncated LevelDB data;
            # a single bad Session Storage shouldn't abort a multi-profile analysis.
            log.warning(f' - Error reading records ({e!r}); possible LevelDB corruption')
            return None

        if ss_ldb_records:
            for origin in ss_ldb_records.iter_hosts():
                origin_kvs = ss_ldb_records.get_all_for_host(origin)
                for key, values in origin_kvs.items():
                    for value in values:
                        record_state = 'Live'
                        if value.is_deleted:
                            record_state = 'Deleted'

                        results.append(Chrome.SessionStorageItem(
                            self.profile_path, origin, key, value.value,
                            value.leveldb_sequence_number, state=record_state, source_path=ss_path))

            # Some records don't have an associated host for some unknown reason; still include them.
            for key, value in ss_ldb_records.iter_orphans():
                record_state = 'Live'
                if value.is_deleted:
                    record_state = 'Deleted'

                results.append(Chrome.SessionStorageItem(
                    self.profile_path, '<orphan>', key, value.value,
                    value.leveldb_sequence_number, state=record_state, source_path=ss_path))

            ss_ldb_records.close()

        self.parsed_storage.extend(results)
        return len(results)

    @staticmethod
    def resolve_indexeddb_blob_refs(record, origin):
        """Walk an IndexedDB record value and replace BlobIndex objects with descriptive strings
        that include the blob file path and metadata.
        """
        BlobIndex = ccl_chromium_reader.ccl_chromium_indexeddb.ccl_blink_value_deserializer.BlobIndex
        blob_base = f'{origin}.indexeddb.blob'

        def _resolve(obj):
            if isinstance(obj, BlobIndex):
                try:
                    info = record.resolve_blob_index(obj)
                    blob_path = os.path.join(
                        blob_base, f'{record.db_id}',
                        f'{info.blob_number >> 8:02x}', f'{info.blob_number:x}')
                    parts = [blob_path]
                    if info.mime_type:
                        parts.append(info.mime_type)
                    if info.size is not None:
                        parts.append(f'{info.size} bytes')
                    if info.file_name:
                        parts.append(info.file_name)
                    return f'[Blob: {"; ".join(parts)}]'
                except Exception:
                    return f'[Blob: unresolved index {obj.index_id}]'
            elif isinstance(obj, dict):
                return {k: _resolve(v) for k, v in obj.items()}
            elif isinstance(obj, list):
                return [_resolve(v) for v in obj]
            else:
                return obj

        return _resolve(record.value)

    def get_indexeddb(self, path, dir_name):
        results = []
        unparsed = ParseFailures('IndexedDB')

        # Grab file list of 'IndexedDB' directory
        idb_path = os.path.join(path, dir_name)
        log.info('IndexedDB:')
        log.info(f' - Reading from {idb_path}')
        log.info(f' - Using ccl_chromium_indexeddb v{ccl_chromium_reader.ccl_chromium_indexeddb.__version__} (ccl_chromium_reader {CCL_CHROMIUM_READER_COMMIT[:12]})')

        if not os.path.isdir(idb_path):
            log.error(f' - {idb_path} is not a directory')
            return None

        idb_storage_listing = os.listdir(idb_path)
        log.debug(f' - {len(idb_storage_listing)} files in IndexedDB directory')

        leveldb_dirs_read = 0
        for storage_directory in idb_storage_listing:
            if not storage_directory.endswith('.leveldb'):
                continue
            leveldb_dirs_read += 1

            origin = storage_directory.split('.indexeddb')[0]
            # Passed even when the directory is absent. With no blob dir ccl raises
            # "Can't resolve blob if blob dir is not set" from outside its per-record
            # handler, which ends the object store; with one, a record whose blob is
            # not on disk is a FileNotFoundError the handler below can skip.
            blob_directory = os.path.join(idb_path, f'{origin}.indexeddb.blob')

            # Budget for this store directory, not for the run: one huge store must not
            # eat the allowance of the ones after it.
            store_budget = self.indexeddb_max_records_per_store
            store_records = 0
            store_records_over_cap = 0

            origin_idb = None
            try:
                origin_idb = ccl_chromium_reader.ccl_chromium_indexeddb.WrappedIndexDB(
                    leveldb_dir=os.path.join(idb_path, f'{origin}.indexeddb.leveldb'), leveldb_blob_dir=blob_directory)

                for database_id in origin_idb.database_ids:
                    database = origin_idb[database_id.dbid_no]
                    for obj_store_name in database.object_store_names:
                        obj_store = database.get_object_store_by_name(obj_store_name)
                        # Records this object store yielded, kept or not. `results` spans
                        # every store read so far, so it cannot say how far this one got.
                        # A record is counted once it is dealt with, so one whose own
                        # handling raises is not counted as read before the failure.
                        obj_store_records = 0
                        store_label = f'{database}.{obj_store_name}'
                        skipped_records = []

                        def skip_unreadable_record(key, _raw, store_label=store_label,
                                                   skipped_records=skipped_records):
                            # ccl calls this instead of raising for a record it cannot
                            # read (a missing blob file, a value with no Blink tag, a
                            # value the deserializer rejects) and then moves on to the
                            # next record. Without it the first such record ends the
                            # object store's generator and every later record is lost.
                            error = sys.exc_info()[1]
                            reason = utils.describe_exception(error) if error else 'Blink type tag not present'
                            raw_key = getattr(key, 'raw_key', b'')
                            skipped_records.append(key)
                            # The record's position in the store keeps the name unique.
                            # A store can hold many versions of one key, and ParseFailures
                            # counts a repeated name once: 106 lost versions of one key
                            # would otherwise be reported as a single unparsed record.
                            position = obj_store_records + len(skipped_records)
                            unparsed.record(
                                f'{store_label} key {raw_key.hex() if isinstance(raw_key, bytes) else raw_key} '
                                f'(record {position} in the store)',
                                f'record could not be read ({reason})')

                        try:
                            for record in obj_store.iterate_records(
                                    bad_deserializer_data_handler=skip_unreadable_record):
                                # Past the cap a record is counted, not kept. Reading on to
                                # the end of the store is what lets the report say exactly
                                # how many were left out.
                                if store_budget is not None and store_records >= store_budget:
                                    store_records_over_cap += 1
                                    obj_store_records += 1
                                    continue
                                store_records += 1

                                record_state = 'Deleted'
                                if record.is_live:
                                    record_state = 'Live'

                                # Store the absolute path (consistent with the other
                                # storage types); the XLSX render makes it relative to
                                # the Profile, e.g. IndexedDB\<origin>.indexeddb.leveldb.
                                record_source_path = os.path.join(idb_path, storage_directory)
                                if record.external_value_path:
                                    record_source_path = os.path.join(
                                        idb_path, f'{origin}.indexeddb.blob', record.external_value_path)

                                record_value = self.resolve_indexeddb_blob_refs(record, origin)

                                # Read defensively: the enclosing except aborts the rest
                                # of this object store, so a key shaped unexpectedly must
                                # cost its own record's metadata, not every record after
                                # it.
                                idb_key = getattr(record, 'key', None)
                                key_type = getattr(getattr(idb_key, 'key_type', None), 'name', None)
                                raw_key = getattr(idb_key, 'raw_key', None)
                                key_value = getattr(idb_key, 'value', None)
                                # A Date key is a JS time in milliseconds; marking it keeps
                                # str() from padding it to six digits. (Dates inside values
                                # are left alone: the value is rendered with repr, which
                                # would show the marker class's name.)
                                if key_type == 'Date' and isinstance(key_value, datetime.datetime):
                                    key_value = utils.with_precision(key_value, 'ms')

                                results.append(Chrome.IndexedDBItem(
                                    self.profile_path, origin, str(key_value), None,
                                    int(record.ldb_seq_no), database=record.database_name,
                                    state=record_state, source_path=record_source_path,
                                    object_store=obj_store_name, key_type=key_type,
                                    key_raw=raw_key.hex() if isinstance(raw_key, (bytes, bytearray)) else None,
                                    value_obj=record_value))
                                obj_store_records += 1
                        except FileNotFoundError as e:
                            unparsed.source(database, f'file not found ({e})')

                        except ValueError as e:
                            unparsed.source(database, f'ValueError ({e})')

                        except Exception as e:
                            # This aborts the rest of this object store's records, so name
                            # what was being read and how far it got -- otherwise there is
                            # no way to tell which data is missing from the output.
                            unparsed.source(
                                f'{database}.{obj_store_name}',
                                f'unexpected exception ({utils.describe_exception(e)}); '
                                f'{obj_store_records} records read from this object store '
                                f'before the failure')
            except ValueError as e:
                unparsed.source(storage_directory, str(e))
                continue

            except Exception as e:
                unparsed.source(storage_directory, f'unexpected exception ({utils.describe_exception(e)})')
                continue

            finally:
                if origin_idb is not None:
                    origin_idb.close()

            if store_records_over_cap:
                # Unparsed records, not an unparsed source: the store was read to the end,
                # so how much is missing is known, and the count shows up in the run's
                # totals and the Unparsed column instead of being inferred from a
                # suspiciously round record count.
                unparsed.record_batch(
                    storage_directory,
                    f'{store_records_over_cap} records past the per-store cap of '
                    f'{store_budget} were not kept',
                    store_records_over_cap)

        # Again, the driver logs the total; this says how many databases it came from,
        # and only mentions the directory listing when it held entries that were not
        # databases (blob directories, strays) so the two numbers differing is explained.
        plural = 'ies' if leveldb_dirs_read != 1 else 'y'
        skipped = len(idb_storage_listing) - leveldb_dirs_read
        detail = f'; {skipped} non-database entr{"ies" if skipped != 1 else "y"} skipped'             if skipped else ''
        log.info(f' - Read {leveldb_dirs_read} IndexedDB director{plural}{detail}')
        self.parsed_storage.extend(results)
        return unparsed.result(len(results))

    @staticmethod
    def load_extension_manifest(extension_path):
        # Get listing of the contents of extension_id directory;
        # this should contain subdirectories for each version of the extension.
        # Version directories are named `<version>_<n>`, so the trailing `_<n>` is the real
        # marker; matching on it (rather than on a dot) still filters out extraneous files
        # like $I30 from FTK, while keeping single-component versions such as `7_0`, which
        # were common in early Chrome and were previously never found at all.
        ext_version_listing = [
            entry for entry in pathlib.Path(extension_path).glob("*_*") if entry.is_dir()]

        # Connect to manifest.json in the latest version directory
        # The version could be missing leading zeros in the string, so this sort accounts
        # for that. Non-numeric components sort last rather than raising: one oddly-named
        # directory used to abort the whole Extensions parse.
        def component_key(part):
            # The sort is reverse=True (newest first), so a non-numeric component
            # ranks *below* every numeric one to land last: a malformed directory
            # should never be preferred over a real version, and must not crash the
            # comparison the way int(part) did. isdigit() alone is not enough of a
            # guard, since it is true for characters like the superscript '2' that
            # int() then rejects.
            numeric = part.isascii() and part.isdigit()
            return (1, int(part), '') if numeric else (0, 0, part)

        def version_sort_key(version_dir):
            # Split the `_<n>` suffix off before splitting the version on '.'. Left
            # attached it mis-orders the last component: '3_0' is not a digit string, so it
            # compared as text and ranked 1.2.3_0 above 1.2.10_0, and int('3_0') is 30 to
            # Python, since underscores are legal in integer literals.
            version, separator, suffix = version_dir.name.rpartition('_')
            if not separator:
                version, suffix = version_dir.name, ''
            return [component_key(part) for part in version.split('.')], component_key(suffix)

        for version in sorted(ext_version_listing, reverse=True, key=version_sort_key):
            manifest_path = version / 'manifest.json'
            try:
                with open(manifest_path, encoding='utf-8', errors='replace') as f:
                    return json.loads(f.read()), version.name

            except (IOError, json.JSONDecodeError) as e:
                log.error(f' - Error opening {manifest_path} for extension {extension_path}; {e}')
                continue

        log.error(f' - Error opening manifest info for extension {extension_path}')
        return None, None

    @staticmethod
    def get_localized_messages(locale_messages, key):
        """ Helper function to extract localized messages with multiple fallbacks. """
        if key.startswith('__'):
            message_key = key[6:-2]  # Extract actual message key
            return (
                    locale_messages.get(message_key, {}).get('message') or
                    locale_messages.get(message_key, {}).get('lower', {}).get('message') or
                    # Google Wallet / Chrome Payments is weird/hidden - name is saved differently
                    # than other extensions
                    locale_messages.get('app_name', {}).get('message') or
                    '<error>'
            )
        return key

    def get_extensions(self, profile, dir_name):
        log.info('Extensions:')

        # Grab listing of 'Extensions' directory
        extension_directory_path = pathlib.Path(profile, dir_name)
        log.info(f' - Reading from {extension_directory_path}')
        if not extension_directory_path.is_dir():
            log.error(f' - {extension_directory_path} is not a directory')
            return None

        ext_listing = os.listdir(extension_directory_path)
        unparsed = ParseFailures('Extensions')
        log.debug(f' - {len(ext_listing)} files in Extensions directory: {str(ext_listing)}')

        # Only process directories with the expected naming convention
        ext_id_re = re.compile(r'^([a-p]{32})$')
        ext_listing = [str(x) for x in ext_listing if ext_id_re.match(x)]
        log.debug(f' - {len(ext_listing)} files in Extensions directory will be processed: {str(ext_listing)}')

        disk_count = 0
        # Process each directory with an ext_id name
        for ext_id in ext_listing:
            manifest, extension_version = self.load_extension_manifest(extension_directory_path / ext_id)

            if not manifest:
                # load_extension_manifest() logs why; count it too, so the number of
                # extensions reported is reconcilable with what is on disk.
                unparsed.source(ext_id, 'manifest could not be read')
                continue

            locale_messages = {}
            if manifest.get('default_locale'):
                locale_messages_path = (
                        extension_directory_path / ext_id / extension_version / '_locales' /
                        manifest['default_locale'] / 'messages.json'
                )
                if locale_messages_path.exists():
                    try:
                        with open(locale_messages_path, encoding='utf-8', errors='replace') as f:
                            locale_messages = json.load(f)
                    except (IOError, json.JSONDecodeError) as e:
                        unparsed.source(ext_id, f'manifest unreadable ({e})')

            name = self.get_localized_messages(locale_messages, manifest.get('name', ''))
            description = self.get_localized_messages(locale_messages, manifest.get('description', ''))

            # Merge into the shared per-extension record. On-disk data is authoritative
            # for name/description/version/manifest, and its content_scripts come from the
            # actual unpacked files (preferred over the Secure Preferences cached copy).
            ext = self._extensions_by_id.get(ext_id)
            if ext is None:
                ext = Chrome.BrowserExtension(
                    profile=profile, ext_id=ext_id, name=name, description=description,
                    version=manifest.get('version'), permissions=manifest.get('permissions'),
                    manifest=json.dumps(manifest))
                self._extensions_by_id[ext_id] = ext
            else:
                ext.name = name or ext.name
                ext.description = description or ext.description
                ext.version = manifest.get('version') or ext.version
                ext.permissions = manifest.get('permissions') or ext.permissions
                ext.manifest = json.dumps(manifest)
            ext.on_disk = True
            ext.profile = profile
            if manifest.get('content_scripts'):
                ext.content_scripts = manifest['content_scripts']
            disk_count += 1

        self._rebuild_installed_extensions()
        return unparsed.result(disk_count)

    def _rebuild_installed_extensions(self):
        """Rebuild installed_extensions['data'] from the merged per-extension records.

        No 'presentation' key is set: the merged extension data is rendered by the
        dedicated nested 'Extensions' worksheet in analysis.generate_excel rather than
        the generic flat-table presentation path.
        """
        data = sorted(self._extensions_by_id.values(),
                      key=lambda e: (e.name or e.ext_id or '').lower())
        self.installed_extensions = {'data': data}

    # Preferences also has entries for extensions that were never installed: hundreds that are
    # on Chrome's blocklist, in some versions. One that was has at least one of these.
    INSTALLED_EXTENSION_KEYS = frozenset(('install_time', 'first_install_time', 'location', 'manifest', 'path'))

    def get_extension_settings(self, path, preferences_file):
        """Parse extensions.settings from the Secure Preferences or the Preferences file.

        Chrome keeps these in one of the two: Preferences in older versions, and in later
        ones where it doesn't protect its settings. If an extension is in both, the Secure
        Preferences one is used, so that file has to be parsed first.

        Records are merged by ext_id into the same per-extension structure
        populated from the on-disk Extensions/ directory by get_extensions(), and the
        install/update times are emitted as timestamped Timeline rows.
        """
        # mojom ManifestLocation -> human-readable
        # From https://source.chromium.org/chromium/chromium/src/+/main:extensions/common/mojom/manifest.mojom
        EXTENSION_LOCATIONS = {
            0: 'Invalid',
            1: 'Internal (Web Store)',
            2: 'External (pref)',
            3: 'External (registry)',
            4: 'Unpacked (developer mode)',
            5: 'Component',
            6: 'External pref download',
            7: 'External policy download',
            8: 'Command line',
            9: 'External policy',
            10: 'External component',
        }
        # Legacy 'state' pref values (historical Extension::State). This key is now obsolete
        # in current Chrome (it appears in ExtensionPrefs' obsolete-keys list; disabled
        # status is tracked via disable_reasons), but older profiles still write it, so we
        # still decode it when present. Pref handling / obsolescence:
        # From https://source.chromium.org/chromium/chromium/src/+/main:extensions/browser/extension_prefs.cc
        EXTENSION_STATES = {
            0: 'Disabled',
            1: 'Enabled',
            2: 'External extension uninstalled',
        }

        log.info(f'Extension Settings ({preferences_file}):')
        pref_path = os.path.join(path, preferences_file)
        source_item = utils.relpath(pref_path, self.profile_path)
        try:
            log.info(f' - Reading from {pref_path}')
            with open(pref_path, encoding='utf-8', errors='replace') as f:
                prefs = json.loads(f.read())
        except Exception as e:
            log.exception(f' - Error decoding {preferences_file} file {pref_path}: {e}')
            return None

        secure = preferences_file == 'Secure Preferences'
        settings = prefs.get('extensions', {}).get('settings', {})
        if not settings:
            log.info(' - No extensions.settings found')
            return 0

        timestamped_items = []
        count = 0
        not_installed = 0

        # Per-extension pref keys (manifest, granted_permissions, withholding_permissions,
        # runtime_granted_permissions, first_install_time, last_update_time, from_webstore,
        # was_installed_by_default, location, state) are defined/written by ExtensionPrefs.
        # From https://source.chromium.org/chromium/chromium/src/+/main:extensions/browser/extension_prefs.cc
        for ext_id, v in settings.items():
            if not isinstance(v, dict):
                continue
            if not secure:
                if not self.INSTALLED_EXTENSION_KEYS & v.keys():
                    not_installed += 1
                    continue
                if getattr(self._extensions_by_id.get(ext_id), 'in_secure_prefs', False):
                    self._extensions_by_id[ext_id].in_preferences = True
                    continue

            manifest = v.get('manifest') if isinstance(v.get('manifest'), dict) else {}

            # Each permission-set pref (granted / withholding / runtime_granted) holds
            # 'api' (API permissions), 'explicit_host' (cross-origin API access), and
            # 'scriptable_host' (content script injection scope) lists.
            def _perm_list(perm_key, sub_key):
                perms = v.get(perm_key)
                if isinstance(perms, dict):
                    return perms.get(sub_key) or []
                return []

            granted_scriptable = _perm_list('granted_permissions', 'scriptable_host')
            withholding_scriptable = _perm_list('withholding_permissions', 'scriptable_host')
            runtime_scriptable = _perm_list('runtime_granted_permissions', 'scriptable_host')

            content_scripts = manifest.get('content_scripts') or []

            location = v.get('location')
            location_str = EXTENSION_LOCATIONS.get(location, location)
            state = v.get('state')
            state_str = EXTENSION_STATES.get(state, state)

            # Prefer first_install_time; fall back to legacy install_time, which Chrome set
            # again on every update ("installed/updated" in extension_prefs.cc).
            raw_install = v.get('first_install_time') or v.get('install_time')
            install_event = 'installed' if v.get('first_install_time') else 'installed or updated'
            raw_update = v.get('last_update_time')
            # An unreadable time is left off (and logged) rather than shown as 1970 or 9999.
            install_dt = utils.to_datetime(
                raw_install, self.timezone, none_on_failure=True) if raw_install else None
            update_dt = utils.to_datetime(
                raw_update, self.timezone, none_on_failure=True) if raw_update else None

            name = manifest.get('name')

            # Merge into the shared per-extension record (order-independent with get_extensions).
            ext = self._extensions_by_id.get(ext_id)
            if ext is None:
                ext = Chrome.BrowserExtension(
                    profile=path, ext_id=ext_id, name=name,
                    description=manifest.get('description'), version=manifest.get('version'),
                    permissions=manifest.get('permissions'), manifest=json.dumps(manifest))
                self._extensions_by_id[ext_id] = ext
            else:
                # Disk data is authoritative for name/description/version/manifest; only
                # fill from here when the on-disk copy didn't provide them.
                if not ext.name:
                    ext.name = name
                if not ext.description:
                    ext.description = manifest.get('description')
                if not ext.version:
                    ext.version = manifest.get('version')
                if not ext.permissions:
                    ext.permissions = manifest.get('permissions')
                if not ext.manifest:
                    ext.manifest = json.dumps(manifest)

            if secure:
                ext.in_secure_prefs = True
            else:
                ext.in_preferences = True
            ext.install_time = install_dt
            ext.install_time_event = install_event if install_dt else None
            ext.update_time = update_dt
            ext.location = location_str
            ext.state = state_str
            # Unpacked extensions store a source 'path' instead of a cached manifest.
            ext.path = v.get('path')
            ext.from_webstore = v.get('from_webstore')
            ext.was_installed_by_default = v.get('was_installed_by_default')
            ext.granted_scriptable_host = granted_scriptable
            ext.withholding_scriptable_host = withholding_scriptable
            ext.runtime_granted_scriptable_host = runtime_scriptable
            ext.granted_api = _perm_list('granted_permissions', 'api')
            ext.withholding_api = _perm_list('withholding_permissions', 'api')
            ext.runtime_granted_api = _perm_list('runtime_granted_permissions', 'api')
            ext.granted_explicit_host = _perm_list('granted_permissions', 'explicit_host')
            ext.withholding_explicit_host = _perm_list('withholding_permissions', 'explicit_host')
            ext.runtime_granted_explicit_host = _perm_list('runtime_granted_permissions', 'explicit_host')
            # On-disk content scripts (actual files) win; otherwise use the cached copy here.
            if not ext.content_scripts and content_scripts:
                ext.content_scripts = content_scripts

            # Emit Timeline rows for install / update events. When the update time equals
            # the install time, emit only the install row.
            display_name = ext.name or ext_id
            value_str = f'Install source: {location_str}'
            if isinstance(v.get('granted_permissions'), dict):
                # Without it, what the extension was granted isn't known.
                value_str += f' | Granted host scope: {", ".join(granted_scriptable) or "none"}'
            timeline_events = [(install_event, install_dt, raw_install)]
            if update_dt is not None and update_dt != install_dt:
                timeline_events.append(('updated', update_dt, raw_update))
            for label, dt, raw in timeline_events:
                if dt is None:
                    continue
                pref_item = Chrome.PreferenceItem(
                    self.profile_path, url=ext_id, timestamp=dt,
                    key=f'{display_name} [{ext_id}]',
                    value=value_str,
                    interpretation='')
                pref_item.row_type = f'extension ({label})'
                pref_item.source_item = source_item
                timestamped_items.append(pref_item)

            count += 1

        self.parsed_artifacts.extend(timestamped_items)
        self._rebuild_installed_extensions()
        log.info(f' - Parsed {count} extension settings entries '
                 f'({len(timestamped_items)} Timeline events)')
        if not_installed:
            log.info(f' - Skipped {not_installed} entries for extensions that were never installed, '
                     f'such as ones on Chrome\'s blocklist')
        return count

    def get_preferences(self, path, preferences_file):
        def check_and_append_pref(parent, pref, value=None, description=None):
            try:
                # If the preference exists, continue
                if pref in parent.keys():
                    # If no value is specified, use the value from the preference JSON
                    if not value:
                        value = parent[pref]
                    # Append the preference dict to our results array
                    results.append({
                        'group': None,
                        'name': pref,
                        'value': value,
                        'description': description
                    })

                else:
                    results.append({
                        'group': None,
                        'name': pref,
                        'value': '<not present>',
                        'description': description
                    })

            except Exception as e:
                log.exception(f' - Exception parsing Preference item: {e}')

        def check_and_append_pref_and_children(parent, pref, value=None, description=None):
            # If the preference exists, continue
            if parent.get(pref):
                # If no value is specified, use the value from the preference JSON
                if not value:
                    value = parent[pref]
                # Append the preference dict to our results array
                results.append({
                    'group': None,
                    'name': pref,
                    'value': value,
                    'description': description
                })

            else:
                results.append({
                    'group': None,
                    'name': pref,
                    'value': '<not present>',
                    'description': description
                })

        def append_group(group, description=None):
            # Append the preference group to our results array
            results.append({
                'group': group,
                'name': None,
                'value': None,
                'description': description
            })

        def append_pref(pref, value=None, description=None):
            results.append({
                'group': None,
                'name': pref,
                'value': value,
                'description': description
            })

        def expand_language_code(code):
            # From https://cs.chromium.org/chromium/src/components/translate/core/browser/translate_language_list.cc
            codes = {
                  'af': 'Afrikaans',
                  'am': 'Amharic',
                  'ar': 'Arabic',
                  'az': 'Azerbaijani',
                  'be': 'Belarusian',
                  'bg': 'Bulgarian',
                  'bn': 'Bengali',
                  'bs': 'Bosnian',
                  'ca': 'Catalan',
                  'ceb': 'Cebuano',
                  'co': 'Corsican',
                  'cs': 'Czech',
                  'cy': 'Welsh',
                  'da': 'Danish',
                  'de': 'German',
                  'el': 'Greek',
                  'en': 'English',
                  'eo': 'Esperanto',
                  'es': 'Spanish',
                  'et': 'Estonian',
                  'eu': 'Basque',
                  'fa': 'Persian',
                  'fi': 'Finnish',
                  'fy': 'Frisian',
                  'fr': 'French',
                  'ga': 'Irish',
                  'gd': 'Scots Gaelic',
                  'gl': 'Galician',
                  'gu': 'Gujarati',
                  'ha': 'Hausa',
                  'haw': 'Hawaiian',
                  'hi': 'Hindi',
                  'hr': 'Croatian',
                  'ht': 'Haitian Creole',
                  'hu': 'Hungarian',
                  'hy': 'Armenian',
                  'id': 'Indonesian',
                  'ig': 'Igbo',
                  'is': 'Icelandic',
                  'it': 'Italian',
                  'iw': 'Hebrew',
                  'ja': 'Japanese',
                  'ka': 'Georgian',
                  'kk': 'Kazakh',
                  'km': 'Khmer',
                  'kn': 'Kannada',
                  'ko': 'Korean',
                  'ku': 'Kurdish',
                  'ky': 'Kyrgyz',
                  'la': 'Latin',
                  'lb': 'Luxembourgish',
                  'lo': 'Lao',
                  'lt': 'Lithuanian',
                  'lv': 'Latvian',
                  'mg': 'Malagasy',
                  'mi': 'Maori',
                  'mk': 'Macedonian',
                  'ml': 'Malayalam',
                  'mn': 'Mongolian',
                  'mr': 'Marathi',
                  'ms': 'Malay',
                  'mt': 'Maltese',
                  'my': 'Burmese',
                  'ne': 'Nepali',
                  'nl': 'Dutch',
                  'no': 'Norwegian',
                  'ny': 'Nyanja',
                  'pa': 'Punjabi',
                  'pl': 'Polish',
                  'ps': 'Pashto',
                  'pt': 'Portuguese',
                  'ro': 'Romanian',
                  'ru': 'Russian',
                  'sd': 'Sindhi',
                  'si': 'Sinhala',
                  'sk': 'Slovak',
                  'sl': 'Slovenian',
                  'sm': 'Samoan',
                  'sn': 'Shona',
                  'so': 'Somali',
                  'sq': 'Albanian',
                  'sr': 'Serbian',
                  'st': 'Southern Sotho',
                  'su': 'Sundanese',
                  'sv': 'Swedish',
                  'sw': 'Swahili',
                  'ta': 'Tamil',
                  'te': 'Telugu',
                  'tg': 'Tajik',
                  'th': 'Thai',
                  'tl': 'Tagalog',
                  'tr': 'Turkish',
                  'uk': 'Ukrainian',
                  'ur': 'Urdu',
                  'uz': 'Uzbek',
                  'vi': 'Vietnamese',
                  'yi': 'Yiddish',
                  'xh': 'Xhosa',
                  'yo': 'Yoruba',
                  'zh-CN': 'Chinese (Simplified)',
                  'zh-TW': 'Chinese (Traditional)',
                  'zu': 'Zulu'
                }
            return codes.get(code, code)

        def translate_account_capabilities(capability_code):
            # From https://cs.chromium.org/chromium/src/components/signin/internal/identity_manager/account_capabilities_list.h
            account_capabilities = {
                "accountcapabilities/ge2dinbnmnqxa": "Fetch family member info",
                "accountcapabilities/haytqlldmfya": "Show email address in UI",
                "accountcapabilities/ge4tenznmnqxa": "Make Chrome search engine choice screen selection",
                "accountcapabilities/gu2dqlldmfya": "Participate in Chrome Privacy Sandbox trials",
                "accountcapabilities/gi2tklldmfya": "Show history sync opt-ins without minor-mode restrictions",
                "accountcapabilities/gu4dmlldmfya": "Toggle auto updates (ChromeOS)",
                "accountcapabilities/ge3dgmjnmnqxa": "Use ChromeOS generative AI features",
                "accountcapabilities/ge2tkmznmnqxa": "Use Copy Editor feature",
                "accountcapabilities/geztenjnmnqxa": "Use DevTools generative AI features",
                "accountcapabilities/gezdsmbnmnqxa": "Use education-focused features",
                "accountcapabilities/ge2tkobnmnqxa": "Use generative AI in Recorder app",
                "accountcapabilities/ge3dgobnmnqxa": "Use generative AI photo editing",
                "accountcapabilities/geytcnbnmnqxa": "Use Manta service",
                "accountcapabilities/gezdcnbnmnqxa": "Use model execution features",
                "accountcapabilities/ge2tknznmnqxa": "Use speaker label in Recorder app",
                "accountcapabilities/g42tslldmfya": "Allowed for machine learning features",
                "accountcapabilities/guzdslldmfya": "Opted into parental supervision",
                "accountcapabilities/ge4tgnznmnqxa": "Subject to account-level enterprise policies",
                "accountcapabilities/he4tolldmfya": "Subject to Chrome Privacy Sandbox restricted measurement notice",
                "accountcapabilities/g44tilldmfya": "Subject to enterprise policies",
                "accountcapabilities/guydolldmfya": "Subject to parental controls",
                "accountcapabilities/giytmnrnmnqxa": "Use Gemini in Chrome (gated by kGlicEligibilitySeparateAccountCapability)",
            }
            return account_capabilities.get(capability_code, capability_code)


        results = []
        timestamped_preference_items = []
        log.info('Preferences:')

        # Open 'Preferences' file
        pref_path = os.path.join(path, preferences_file)
        source_item = utils.relpath(pref_path, self.profile_path)
        try:
            log.info(f' - Reading from {pref_path}')
            with open(pref_path, encoding='utf-8', errors='replace') as f:
                prefs = json.loads(f.read())

        except Exception as e:
            log.exception(f' - Error decoding Preferences file {pref_path}: {e} '
                          f'({self.describe_file_contents(pref_path)})')
            return None

        # Account Information
        if prefs.get('account_info'):
            append_group('Account Information')
            for account in prefs['account_info']:
                for account_item in list(account.keys()):
                    if account_item == 'accountcapabilities':
                        capability_string = ''
                        # A Tribool (components/signin/public/identity_manager/tribool.h):
                        # 1 is true, 0 is false and -1 is unknown.
                        for accountcapability, enabled in account[account_item].items():
                            if enabled == 1:
                                capability_string += f'{translate_account_capabilities(accountcapability)}; '
                        append_pref("Account Capabilities", capability_string)
                        continue
                    append_pref(account_item, account[account_item])

        # Local file paths
        append_group('Local file paths')
        if prefs.get('download'):
            check_and_append_pref(prefs['download'], 'default_directory')
        if prefs.get('printing'):
            if prefs.get('print_preview_sticky_settings'):
                check_and_append_pref(prefs['printing']['print_preview_sticky_settings'], 'savePath')
        if prefs.get('savefile'):
            check_and_append_pref(prefs['savefile'], 'default_directory')
        if prefs.get('selectfile'):
            check_and_append_pref(prefs['selectfile'], 'last_directory')

        # Autofill
        if prefs.get('autofill'):
            append_group('Autofill')
            check_and_append_pref(prefs['autofill'], 'enabled')

        # Network Prediction
        if prefs.get('net'):
            # NetworkPredictionOptions. The enum was reassigned when network prediction was
            # merged into the preloading setting; older profiles used 0=Always, 1=WifiOnly,
            # 2=Never. Current values:
            # Ref: https://source.chromium.org/chromium/chromium/src/+/main:chrome/browser/preloading/preloading_prefs.h
            NETWORK_PREDICTION_OPTIONS = {
                0: 'Standard preloading',
                1: 'WiFi only (deprecated; = default)',
                2: 'No preloading',
                3: 'Extended preloading',
            }
            append_group('Network Prefetching')
            check_and_append_pref(prefs['net'], 'network_prediction_options',
                                  NETWORK_PREDICTION_OPTIONS.get(prefs['net'].get('network_prediction_options')))

        # Clearing Chrome Data
        if prefs.get('browser'):
            append_group('Clearing Chrome Data')
            if prefs['browser'].get('last_clear_browsing_data_time'):
                check_and_append_pref(
                    prefs['browser'], 'last_clear_browsing_data_time',
                    utils.friendly_date(prefs['browser']['last_clear_browsing_data_time']),
                    'Last time the history was cleared')
            check_and_append_pref(prefs['browser'], 'clear_lso_data_enabled')
            if prefs['browser'].get('clear_data'):
                try:
                    check_and_append_pref(
                        prefs['browser']['clear_data'], 'time_period',
                        description='0: past hour; 1: past day; 2: past week; 3: last 4 weeks; '
                                    '4: the beginning of time')
                    check_and_append_pref(prefs['browser']['clear_data'], 'content_licenses')
                    check_and_append_pref(prefs['browser']['clear_data'], 'hosted_apps_data')
                    check_and_append_pref(prefs['browser']['clear_data'], 'cookies')
                    check_and_append_pref(prefs['browser']['clear_data'], 'download_history')
                    check_and_append_pref(prefs['browser']['clear_data'], 'browsing_history')
                    check_and_append_pref(prefs['browser']['clear_data'], 'passwords')
                    check_and_append_pref(prefs['browser']['clear_data'], 'form_data')
                except Exception as e:
                    log.exception(f' - Exception parsing Preference item: {e}')

        append_group('Per Host Zoom Levels', 'These settings persist even when the history is cleared, and may be '
                                             'useful in some cases.')

        # Source: https://source.chromium.org/chromium/chromium/src/+/main:third_party/blink/common/page/page_zoom.cc
        def zoom_level_to_zoom_factor(zoom_level):
            if not zoom_level:
                return ''
            try:
                zoom_factor = round(math.pow(1.2, zoom_level), 2)
                return f'{zoom_factor:.0%}'
            except:
                return zoom_level

        # There may be per_host_zoom_levels keys in at least two locations: profile.per_host_zoom_levels and
        # partition.per_host_zoom_levels. The "profile." location may have been deprecated; unsure.
        if prefs.get('profile'):
            if prefs['profile'].get('per_host_zoom_levels'):
                try:
                    for zoom in list(prefs['profile']['per_host_zoom_levels'].keys()):
                        check_and_append_pref(prefs['profile']['per_host_zoom_levels'], zoom,
                                              zoom_level_to_zoom_factor(zoom))
                except Exception as e:
                    log.exception(f' - Exception parsing Preference item: {e}')

        if prefs.get('partition'):
            if prefs['partition'].get('per_host_zoom_levels'):
                try:
                    for partition_key, zoom_levels in list(prefs['partition']['per_host_zoom_levels'].items()):
                        for host, config in zoom_levels.items():
                            if isinstance(config, float):
                                # Example:
                                #  "dfir.blog": -0.5778829311823857
                                append_pref(host, zoom_level_to_zoom_factor(config))
                            elif isinstance(config, dict):
                                # Example:
                                # "dfir.blog": {
                                #     "last_modified": "13252995901366133",
                                #     "zoom_level": -0.5778829311823857
                                #   }
                                append_pref(host, zoom_level_to_zoom_factor(config.get('zoom_level')))
                                timestamped_preference_item = Chrome.SiteSetting(
                                    self.profile_path, url=host,
                                    timestamp=utils.to_datetime(config.get('last_modified'), self.timezone),
                                    key=f'per_host_zoom_levels [in {preferences_file}.partition]',
                                    value=f'Changed zoom level to {zoom_level_to_zoom_factor(config.get("zoom_level"))}',
                                    interpretation='')
                                timestamped_preference_item.row_type += ' (zoom level)'
                                timestamped_preference_item.source_item = source_item
                                timestamped_preference_items.append(timestamped_preference_item)
                except Exception as e:
                    log.exception(f' - Exception parsing Preference item: {e}')

        if prefs.get('password_manager'):
            if prefs['password_manager'].get('profile_store_date_last_used_for_filling'):
                timestamped_preference_item = Chrome.SiteSetting(
                    self.profile_path, url='',
                    timestamp=utils.to_datetime(
                        prefs['password_manager']['profile_store_date_last_used_for_filling'], self.timezone),
                    key=f'profile_store_date_last_used_for_filling [in {preferences_file}.password_manager]',
                    value=prefs['password_manager']['profile_store_date_last_used_for_filling'], interpretation='')
                timestamped_preference_item.row_type += ' (password fill)'
                timestamped_preference_item.source_item = source_item
                timestamped_preference_items.append(timestamped_preference_item)

        if prefs.get('profile'):
            if prefs['profile'].get('content_settings'):
                if prefs['profile']['content_settings'].get('pattern_pairs'):
                    try:
                        append_group('Profile Content Settings', 'These settings persist even when the history is '
                                                                 'cleared, and may be useful in some cases.')
                        for pair in list(prefs['profile']['content_settings']['pattern_pairs'].keys()):
                            # Adding the space before the domain prevents Excel from freaking out...  idk.
                            append_pref(' '+str(pair), str(prefs['profile']['content_settings']['pattern_pairs'][pair]))
                    except Exception as e:
                        log.exception(f' - Exception parsing Preference item: {e}')

                if prefs['profile']['content_settings'].get('exceptions'):

                    for exception_type, exception_data in prefs['profile']['content_settings']['exceptions'].items():
                        try:
                            if not isinstance(exception_data, dict):
                                continue
                            for origin, pref_data in exception_data.items():
                                if pref_data.get('last_modified') and pref_data.get('last_modified') != '0':
                                    row_type_suffix = ' (modified)'
                                    interpretation = ''

                                    # The setting value can be an int that maps to an enum, or a dict for a more
                                    # complicated setting. If it's the simpler int value, translate the enum.
                                    content_settings_values = {
                                        0: 'default',
                                        1: 'allow',
                                        2: 'block'
                                    }

                                    if isinstance(pref_data.get('setting'), int):
                                        interpretation = f'"{exception_type}" set to {pref_data["setting"]} ' \
                                                         f'({content_settings_values.get(pref_data["setting"])})'

                                    pref_item = Chrome.SiteSetting(
                                        self.profile_path, url=origin,
                                        timestamp=utils.to_datetime(pref_data['last_modified'], self.timezone),
                                        key=f'{exception_type} '
                                            f'[in {preferences_file}.profile.content_settings.exceptions]',
                                        value=str(pref_data), interpretation=interpretation)
                                    pref_item.row_type += row_type_suffix
                                    pref_item.source_item = source_item
                                    timestamped_preference_items.append(pref_item)

                                if exception_type.endswith('_engagement'):
                                    row_type_suffix = ' (engagement)'
                                    media_playback_time = pref_data['setting'].get('lastMediaPlaybackTime', 0.0)
                                    engagement_time = pref_data['setting'].get('lastEngagementTime', 0.0)

                                    if media_playback_time:
                                        engagement_item = Chrome.SiteSetting(
                                            self.profile_path, url=origin,
                                            timestamp=utils.to_datetime(media_playback_time, self.timezone),
                                            key=f'lastMediaPlaybackTime in {preferences_file}.profile.'
                                                f'content_settings.exceptions.media_engagement]',
                                            value=str(pref_data), interpretation='')
                                        engagement_item.row_type += row_type_suffix
                                        engagement_item.source_item = source_item
                                        timestamped_preference_items.append(engagement_item)

                                    elif engagement_time:
                                        engagement_item = Chrome.SiteSetting(
                                            self.profile_path, url=origin,
                                            timestamp=utils.to_datetime(engagement_time, self.timezone),
                                            key=f'lastEngagementTime in {preferences_file}.profile.'
                                                f'content_settings.exceptions.site_engagement]',
                                            value=str(pref_data), interpretation='')
                                        engagement_item.row_type += row_type_suffix
                                        engagement_item.source_item = source_item
                                        timestamped_preference_items.append(engagement_item)

                        except Exception as e:
                            log.exception(f' - Exception parsing Preference item: {e}')

                if prefs['profile']['content_settings'].get('permission_actions'):
                    permission_action_enum = {
                        0: 'granted',
                        1: 'denied',
                        2: 'dismissed',
                        3: 'ignored',
                        4: 'revoked',
                        5: 'granted once'
                    }

                    prompt_disposition_enum = {
                        0: "no prompt (ex: changed via settings)",
                        1: "anchored bubble under padlock (desktop)",
                        2: "static right-side location-bar icon (desktop)",
                        3: "animated right-side location-bar icon (desktop)",
                        4: "modal dialog (android)",
                        5: "collapsed bottom infobar (android)",
                        6: "chip on left-hand side of location bar (desktop)",
                        7: "no UI shown (tab closed with pending request)",
                        8: "custom modal dialog",
                        9: "quiet left-side chip; click shows bubble (desktop)",
                        10: "message bubble UI; infobar alternative (android)",
                        11: "quiet abusive chip; auto-shows bubble (desktop)",
                        12: "left-side chip; auto-shows bubble (desktop)",
                        13: "anchored bubble from clicking permission element",
                        14: "native OS permission prompt (macos)",
                        15: "loud message bubble UI (android)",
                    }

                    for permission_type, permission_data_list in prefs['profile']['content_settings']['permission_actions'].items():
                        for permission_data in permission_data_list:
                            interpretation = f'{permission_type} permission was {permission_action_enum.get(permission_data.get("action"))}'

                            if permission_data.get('prompt_disposition'):
                                interpretation += f' via {prompt_disposition_enum.get(permission_data["prompt_disposition"])}'

                            perm_item = Chrome.SiteSetting(
                                self.profile_path, url='',
                                timestamp=utils.to_datetime(permission_data['time'], self.timezone),
                                key=f'{permission_type} '
                                    f'[in {preferences_file}.profile.content_settings.permission_actions]',
                                value=str(permission_data), interpretation=interpretation)
                            perm_item.row_type = 'permission action'
                            perm_item.source_item = source_item
                            timestamped_preference_items.append(perm_item)

        if prefs.get('extensions'):
            if prefs['extensions'].get('autoupdate'):
                # Example (from in Preferences file):
                # "extensions": {
                #     ...
                #     "autoupdate": {
                #         "last_check": "13162668769688981",
                #         "next_check": "13162686093672995"
                #     },
                try:
                    if prefs['extensions']['autoupdate'].get('last_check'):
                        pref_item = Chrome.PreferenceItem(
                            self.profile_path, url='',
                            timestamp=utils.to_datetime(prefs['extensions']['autoupdate']['last_check'], self.timezone),
                            key=f'autoupdate.last_check [in {preferences_file}.extensions]',
                            value=prefs['extensions']['autoupdate']['last_check'], interpretation='')
                        pref_item.source_item = source_item
                        timestamped_preference_items.append(pref_item)
                except Exception as e:
                    log.exception(f' - Exception parsing Preference item: {e}')

        if prefs.get('sessions'):
            if prefs['sessions'].get('event_log'):
                # Source: https://source.chromium.org/chromium/chromium/src/
                #  +/main:chrome/browser/sessions/session_service_log.h
                session_types = {
                    0: 'Start (The profile was started)',
                    1: 'Restore (A restore was triggered)',
                    2: 'Exit (The profile was shut down)',
                    3: 'Write Error (an error in writing the file occurred)',
                    4: 'Restore canceled',
                    5: 'Restore initiated (browser will ask SessionService to restore async)',
                }

                for session_event in prefs['sessions']['event_log']:
                    pref_item = Chrome.PreferenceItem(
                        self.profile_path, url='',
                        timestamp=utils.to_datetime(session_event['time'], self.timezone),
                        key=f'Session event log [in {preferences_file}.sessions]',
                        value=str(session_event),
                        interpretation=f'{session_event["type"]} - '
                                       f'{session_types.get(session_event["type"], "Unknown type")}')
                    pref_item.row_type = 'session'
                    pref_item.source_item = source_item
                    timestamped_preference_items.append(pref_item)

        if prefs.get('signin'):
            if prefs['signin'].get('signedin_time'):
                # Example (from in Preferences file):
                # "signin": {
                #     "signedin_time": "13196354823425155"
                #  },
                try:
                    pref_item = Chrome.PreferenceItem(
                        self.profile_path, url='',
                        timestamp=utils.to_datetime(prefs['signin']['signedin_time'], self.timezone),
                        key=f'signedin_time [in {preferences_file}.signin]',
                        value=prefs['signin']['signedin_time'], interpretation='')
                    pref_item.source_item = source_item
                    timestamped_preference_items.append(pref_item)
                except Exception as e:
                    log.exception(f' - Exception parsing Preference item: {e}')

        if prefs.get('sync'):
            append_group('Sync Settings')
            if prefs['sync'].get('last_poll_time'):
                check_and_append_pref(prefs['sync'], 'last_poll_time',
                                      utils.friendly_date(prefs['sync']['last_poll_time']))

            if prefs['sync'].get('last_synced_time'):
                check_and_append_pref(prefs['sync'], 'last_synced_time',
                                      utils.friendly_date(prefs['sync']['last_synced_time']))

            sync_enabled_items = ['apps', 'autofill', 'bookmarks', 'cache_guid', 'extensions', 'gaia_id',
                                  'has_setup_completed', 'keep_everything_synced', 'passwords', 'preferences',
                                  'requested', 'tabs', 'themes', 'typed_urls']

            for sync_pref in list(prefs['sync'].keys()):
                if sync_pref not in sync_enabled_items:
                    continue

                check_and_append_pref(prefs['sync'], sync_pref)

        if prefs.get('translate_last_denied_time_for_language'):
            try:
                for lang_code, timestamp in prefs['translate_last_denied_time_for_language'].items():
                    # Example (from in Preferences file):
                    # "translate_last_denied_time_for_language": {
                    #   'ar': 1438733440742.06,
                    #   'th': [1447786189498.162],
                    #   'hi': 1438798234384.275,
                    #  },
                    if isinstance(timestamp, list):
                        timestamp = timestamp[0]
                    assert isinstance(timestamp, float)
                    pref_item = Chrome.PreferenceItem(
                        self.profile_path, url='', timestamp=utils.to_datetime(timestamp, self.timezone),
                        key=f'translate_last_denied_time_for_language [in {preferences_file}]',
                        value=f'{lang_code}: {timestamp}',
                        interpretation=f'Declined to translate page from {expand_language_code(lang_code)}')
                    pref_item.source_item = source_item
                    timestamped_preference_items.append(pref_item)
            except Exception as e:
                log.exception(f' - Exception parsing Preference item: {e}')

        if prefs.get('profile'):
            if prefs['profile'].get('creation_time'):
                try:
                    pref_item = Chrome.PreferenceItem(
                        self.profile_path, url='',
                        timestamp=utils.to_datetime(prefs['profile']['creation_time'], self.timezone),
                        key=f'creation_time [in {preferences_file}.profile]',
                        value=prefs['profile']['creation_time'], interpretation='')
                    pref_item.row_type = 'profile creation'
                    pref_item.source_item = source_item
                    timestamped_preference_items.append(pref_item)
                except Exception as e:
                    log.exception(f' - Exception parsing Preference item: {e}')

        # There are multiple instances of a preference item with the key as a descriptive name
        # and the value as a timestamp. Try to parse these generically (with a timestamp "floor"
        # to not erroneously parse any integer or boolean values as very small timestamps).
        # Keys that are explicitly parsed above are skipped here to avoid duplicates.
        explicitly_parsed_keys = {'profile.creation_time'}
        timestamp_floor = datetime.datetime(2010, 1, 1, 0, 0, tzinfo=datetime.timezone.utc)

        def parse_potential_timestamp_preference_value(key_label, raw_value):
            if key_label in explicitly_parsed_keys:
                return
            if isinstance(raw_value, (list, dict)):
                return

            # Most preferences are not times, so one that doesn't convert is just skipped.
            parsed_timestamp = utils.to_datetime(
                raw_value, timezone=self.timezone, quiet=True, none_on_failure=True)
            if parsed_timestamp is None or parsed_timestamp < timestamp_floor:
                return

            pref_item = Chrome.PreferenceItem(
                self.profile_path, url='', timestamp=parsed_timestamp,
                key=f'{key_label} [in {preferences_file}]',
                value=f'{raw_value}', interpretation='')
            pref_item.source_item = source_item
            timestamped_preference_items.append(pref_item)

        for top_level_key, value in prefs.items():
            parse_potential_timestamp_preference_value(top_level_key, value)

            if isinstance(value, dict):
                # Try the same approach one level deep as well
                for second_level_key, second_value in value.items():
                    parse_potential_timestamp_preference_value(f'{top_level_key}.{second_level_key}', second_value)

        self.parsed_artifacts.extend(timestamped_preference_items)

        preference_count = len(results) + len(timestamped_preference_items)

        try:
            profile_folder = os.path.split(path)[1]
        except:
            profile_folder = 'error'

        presentation = {'title': f'Preferences ({profile_folder})',
                        'columns': [
                            {'display_name': 'Group',
                             'data_name': 'group',
                             'display_width': 8},
                            {'display_name': 'Setting Name',
                             'data_name': 'name',
                             'display_width': 40},
                            {'display_name': 'Value',
                             'data_name': 'value',
                             'display_width': 35},
                            {'display_name': 'Description',
                             'data_name': 'description',
                             'display_width': 60},
                            ]}

        # 'browser' is the engine family, which the JSONL preference records are named by.
        self.preferences.append({'data': results, 'presentation': presentation, 'browser': 'Chrome'})
        return preference_count

    def get_platform_notifications(self, path, dir_name):
        try:
            from pyhindsight.lib.ccl_chromium_reader.ccl_chromium_notifications import NotificationReader
        except ImportError as e:
            log.exception(f' - Exception importing ccl_chromium_notifications: {e}')
            return None

        result_list = []
        unparsed = ParseFailures('Platform Notifications')
        log.info('Platform Notifications:')
        pn_root_path = os.path.join(path, dir_name)
        log.info(f' - Reading from {pn_root_path}')
        source_item = utils.relpath(pn_root_path, self.profile_path)

        try:
            with NotificationReader(pathlib.Path(pn_root_path)) as reader:
                for notification in reader.read_notifications():
                    try:
                        # CCL returns naive UTC datetimes; mark as UTC before timezone conversion
                        creation_time = notification.creation_time.replace(
                            tzinfo=datetime.timezone.utc)
                        timestamp = utils.to_datetime(creation_time, self.timezone)

                        # Build structured value with available fields (excluding title, shown in key)
                        value_parts = []
                        if notification.body:
                            value_parts.append(f'Body: {notification.body}')
                        if notification.icon:
                            value_parts.append(f'Icon: {notification.icon}')
                        if notification.image:
                            value_parts.append(f'Image: {notification.image}')
                        if notification.badge:
                            value_parts.append(f'Badge: {notification.badge}')
                        if notification.closed_reason is not None:
                            value_parts.append(f'Closed Reason: {notification.closed_reason.name}')
                        if notification.timestamp:
                            value_parts.append(f'App Timestamp: {notification.timestamp}')
                        if notification.time_until_first_click_millis:
                            value_parts.append(f'First Click: {notification.time_until_first_click_millis}ms')
                        if notification.time_until_last_click_millis:
                            value_parts.append(f'Last Click: {notification.time_until_last_click_millis}ms')
                        if notification.time_until_close_millis:
                            value_parts.append(f'Close Time: {notification.time_until_close_millis}ms')
                        if notification.actions:
                            actions_str = '; '.join(
                                f'{a.title} ({a.action})' for a in notification.actions if a.title)
                            if actions_str:
                                value_parts.append(f'Actions: {actions_str}')
                        if notification.data is not None:
                            value_parts.append(f'Data: {notification.data}')

                        value = '\n'.join(value_parts)

                        pn_record = Chrome.SiteSetting(
                            self.profile_path, url=notification.origin,
                            timestamp=timestamp,
                            key=notification.title or '',
                            value=value, interpretation='')
                        pn_record.row_type = 'notification (shown)'
                        pn_record.source_item = source_item
                        result_list.append(pn_record)

                        # Create click event records from first/last click offsets
                        click_times = set()
                        if notification.time_until_first_click_millis:
                            click_times.add(notification.time_until_first_click_millis)
                        if notification.time_until_last_click_millis:
                            click_times.add(notification.time_until_last_click_millis)

                        for click_ms in click_times:
                            click_timestamp = utils.to_datetime(
                                creation_time + datetime.timedelta(milliseconds=click_ms),
                                self.timezone)
                            click_record = Chrome.SiteSetting(
                                self.profile_path, url=notification.origin,
                                timestamp=click_timestamp,
                                key=notification.title or '',
                                value=value, interpretation='')
                            click_record.row_type = 'notification (clicked)'
                            click_record.source_item = source_item
                            result_list.append(click_record)

                    except Exception as e:
                        unparsed.record('platform notification', f'could not parse ({e})')

        except Exception as e:
            log.warning(f' - Could not open {pn_root_path} as LevelDB; {e}')
            return None

        self.parsed_artifacts.extend(result_list)
        return unparsed.result(len(result_list))

    def get_service_workers(self, path, dir_name):
        """Parse service worker registrations from the Service Worker/Database LevelDB.

        Decodes the ServiceWorkerRegistrationData protobuf stored under REG: keys.
        See content/browser/service_worker/service_worker_database.proto in Chromium.
        """
        results = []
        unparsed = ParseFailures('Service Workers')

        sw_root_path = os.path.join(path, dir_name)
        ldb_path = os.path.join(sw_root_path, 'Database')
        log.info('Service Workers:')
        log.info(f' - Reading from {ldb_path}')

        if not os.path.isdir(ldb_path):
            log.error(f' - {ldb_path} is not a directory')
            return None

        log.info(f' - Using ccl_leveldb v{ccl_chromium_reader.storage_formats.ccl_leveldb.__version__} (ccl_chromium_reader {CCL_CHROMIUM_READER_COMMIT[:12]})')

        ldb_records = None
        try:
            ldb_records = ccl_chromium_reader.storage_formats.ccl_leveldb.RawLevelDb(pathlib.Path(ldb_path))
        except ValueError as e:
            log.warning(f' - Error reading records ({e}); possible LevelDB corruption')
            return None

        from pyhindsight.lib.proto.components.services.storage.service_worker.service_worker_database_pb2 import \
            ServiceWorkerRegistrationData, ServiceWorkerResourceRecord
        from pyhindsight.lib.sw_user_data import decode_user_data

        def enum_name(descriptor, value):
            if value is None:
                return None
            ev = descriptor.values_by_number.get(value)
            return ev.name if ev else value

        # Pass 1: scan the entire LDB to build lookup maps. PRES (purgeable)
        # records carry only the resource_id in their key; to backfill the
        # scope we need resource_id -> version_id (from RES:/URES: keys, even
        # deleted ones in the log) and version_id -> scope_url (from any REG:
        # value, live or historical). RES:/URES: scopes also benefit, since
        # iteration order isn't guaranteed to put REG: before its resources.
        # REG_USER_DATA: records use registration_id directly (not version_id),
        # so we also build registration_id -> scope_url.
        seen_reg_ids = set()
        version_to_scope = {}
        regid_to_scope = {}
        resource_to_version = {}
        # resource_id -> (url, sha256_hex_or_None) from RES:/URES: proto values.
        # Used to enrich ScriptCache/ body rows with the URL the script was
        # fetched from and to verify on-disk bytes against the LDB-recorded hash.
        resource_to_record = {}

        for record in utils.iterate_leveldb_records(ldb_records, unparsed):
            key = record.user_key
            if key.startswith(b'REG:'):
                nul_pos = key.rfind(b'\x00')
                if nul_pos > len(b'REG:'):
                    try:
                        seen_reg_ids.add(int(key[nul_pos + 1:]))
                    except ValueError:
                        pass
                if record.value:
                    try:
                        reg = ServiceWorkerRegistrationData()
                        reg.ParseFromString(record.value)
                        version_to_scope.setdefault(reg.version_id, reg.scope_url)
                        regid_to_scope.setdefault(reg.registration_id, reg.scope_url)
                    except Exception:
                        pass
            elif key.startswith(b'RES:') or key.startswith(b'URES:'):
                prefix_len = 4 if key.startswith(b'RES:') else 5
                rest = key[prefix_len:]
                nul_pos = rest.find(b'\x00')
                if nul_pos < 0:
                    continue
                try:
                    version_id = int(rest[:nul_pos])
                    resource_id = int(rest[nul_pos + 1:])
                except ValueError:
                    continue
                resource_to_version.setdefault(resource_id, version_id)
                if record.value and resource_id not in resource_to_record:
                    try:
                        rr = ServiceWorkerResourceRecord()
                        rr.ParseFromString(record.value)
                        url = rr.url if rr.HasField('url') else None
                        sha = rr.sha256_checksum if rr.HasField('sha256_checksum') else None
                        resource_to_record[resource_id] = (url, sha)
                    except Exception:
                        pass

        def scope_for_resource(resource_id, version_id=None):
            if version_id is None:
                version_id = resource_to_version.get(resource_id)
            if version_id is None:
                return None, None
            return version_id, version_to_scope.get(version_id)

        # User-data dispatcher lives in pyhindsight.lib.sw_user_data; each
        # known REG_USER_DATA: subsystem has its own decoder module. Imported
        # at the top of this method.

        # Pass 2: emit records, using the maps to enrich resource rows.
        regid_to_origin_records = []
        registration_count = 0
        resource_count = 0
        user_data_count = 0

        try:
            for record in utils.iterate_leveldb_records(ldb_records, unparsed):
                key = record.user_key

                if key.startswith(b'REG:'):
                    if not record.value:
                        continue  # deletion marker

                    reg = ServiceWorkerRegistrationData()
                    try:
                        reg.ParseFromString(record.value)
                    except Exception as e:
                        unparsed.record('REG record', f'could not decode ({e})')
                        continue

                    nav_preload_enabled = None
                    nav_preload_header = None
                    if reg.HasField('navigation_preload_state'):
                        nav_preload_enabled = reg.navigation_preload_state.enabled
                        if reg.navigation_preload_state.HasField('header'):
                            nav_preload_header = reg.navigation_preload_state.header

                    results.append(Chrome.ServiceWorkerItem(
                        profile=self.profile_path,
                        origin=reg.scope_url,
                        scope_url=reg.scope_url,
                        script_url=reg.script_url,
                        registration_id=reg.registration_id,
                        version_id=reg.version_id,
                        is_active=reg.is_active,
                        has_fetch_handler=reg.has_fetch_handler,
                        last_update_check_time=utils.to_datetime(reg.last_update_check_time, self.timezone),
                        resources_total_size_bytes=reg.resources_total_size_bytes if reg.HasField(
                            'resources_total_size_bytes') else None,
                        navigation_preload_enabled=nav_preload_enabled,
                        navigation_preload_header=nav_preload_header,
                        update_via_cache=enum_name(
                            ServiceWorkerRegistrationData.ServiceWorkerUpdateViaCacheType.DESCRIPTOR,
                            reg.update_via_cache),
                        script_type=enum_name(
                            ServiceWorkerRegistrationData.ServiceWorkerScriptType.DESCRIPTOR,
                            reg.script_type),
                        script_response_time=utils.to_datetime(reg.script_response_time, self.timezone)
                            if reg.HasField('script_response_time') else None,
                        seq=record.seq,
                        state=record.state.name,
                        source_path=str(record.origin_file),
                    ))
                    registration_count += 1

                elif key.startswith(b'REGID_TO_ORIGIN:'):
                    try:
                        reg_id = int(key[len(b'REGID_TO_ORIGIN:'):])
                    except ValueError:
                        continue
                    origin = record.value.decode('utf-8', errors='replace') if record.value else ''
                    regid_to_origin_records.append((record, reg_id, origin))

                elif key.startswith(b'RES:') or key.startswith(b'URES:'):
                    is_committed = key.startswith(b'RES:')
                    prefix = b'RES:' if is_committed else b'URES:'
                    rest = key[len(prefix):]
                    nul_pos = rest.find(b'\x00')
                    if nul_pos < 0:
                        continue
                    try:
                        version_id = int(rest[:nul_pos])
                        resource_id_from_key = int(rest[nul_pos + 1:])
                    except ValueError:
                        continue

                    url = None
                    size_bytes = None
                    sha256 = None
                    if record.value:
                        rr = ServiceWorkerResourceRecord()
                        try:
                            rr.ParseFromString(record.value)
                            url = rr.url
                            size_bytes = rr.size_bytes if rr.HasField('size_bytes') else None
                            sha256 = rr.sha256_checksum if rr.HasField('sha256_checksum') else None
                        except Exception as e:
                            log.warning(f' - Failed to decode {prefix.decode()} record: {e}')

                    results.append(Chrome.ServiceWorkerResourceItem(
                        profile=self.profile_path,
                        scope_url=version_to_scope.get(version_id),
                        version_id=version_id,
                        resource_id=resource_id_from_key,
                        url=url,
                        size_bytes=size_bytes,
                        sha256_checksum=sha256,
                        resource_state='committed' if is_committed else 'uncommitted',
                        seq=record.seq,
                        state=record.state.name,
                        source_path=str(record.origin_file),
                    ))
                    resource_count += 1

                elif key.startswith(b'PRES:'):
                    # Purgeable: empty value, key carries only the resource_id.
                    # Backfill version_id and scope from the maps built in pass 1.
                    try:
                        resource_id = int(key[len(b'PRES:'):])
                    except ValueError:
                        continue
                    version_id, scope = scope_for_resource(resource_id)
                    results.append(Chrome.ServiceWorkerResourceItem(
                        profile=self.profile_path,
                        scope_url=scope,
                        version_id=version_id,
                        resource_id=resource_id,
                        url=None,
                        size_bytes=None,
                        sha256_checksum=None,
                        resource_state='purgeable',
                        seq=record.seq,
                        state=record.state.name,
                        source_path=str(record.origin_file),
                    ))
                    resource_count += 1

                elif key.startswith(b'REG_USER_DATA:'):
                    # REG_USER_DATA:<registration_id>\x00<user_data_key>
                    # Value is opaque bytes, often a subsystem-defined protobuf.
                    rest = key[len(b'REG_USER_DATA:'):]
                    nul_pos = rest.find(b'\x00')
                    if nul_pos < 0:
                        continue
                    try:
                        ud_reg_id = int(rest[:nul_pos])
                    except ValueError:
                        continue
                    try:
                        user_data_key = rest[nul_pos + 1:].decode('utf-8')
                    except UnicodeDecodeError:
                        user_data_key = rest[nul_pos + 1:].decode('utf-8', errors='replace')

                    if record.value:
                        subsystem, decoded, event_time = decode_user_data(
                            user_data_key, record.value, self.timezone)
                    else:
                        subsystem, decoded, event_time = ('user data', '', None)  # deletion marker

                    item = Chrome.ServiceWorkerUserDataItem(
                        profile=self.profile_path,
                        scope_url=regid_to_scope.get(ud_reg_id),
                        registration_id=ud_reg_id,
                        user_data_key=user_data_key,
                        subsystem=subsystem,
                        decoded_value=decoded,
                        raw_value_size=len(record.value) if record.value else 0,
                        seq=record.seq,
                        state=record.state.name,
                        source_path=str(record.origin_file),
                        event_time=event_time,
                    )
                    item.row_type = f'service worker ({subsystem})'
                    results.append(item)
                    user_data_count += 1

            # Orphan REGID_TO_ORIGIN entries: live reverse-index records whose
            # registration_id never appeared in any REG: key in this LDB. These
            # indicate a SW that was registered, then had its REG: record
            # cleaned up (or compacted away) without the reverse index also
            # being deleted — useful "ghost" evidence.
            orphan_count = 0
            for rec, reg_id, origin in regid_to_origin_records:
                if reg_id in seen_reg_ids:
                    continue
                if rec.state.name != 'Live':
                    continue
                orphan = Chrome.ServiceWorkerItem(
                    profile=self.profile_path,
                    origin=origin,
                    scope_url=origin,
                    script_url=None,
                    registration_id=reg_id,
                    version_id=None,
                    is_active=None,
                    has_fetch_handler=None,
                    last_update_check_time=None,
                    resources_total_size_bytes=None,
                    navigation_preload_enabled=None,
                    navigation_preload_header=None,
                    update_via_cache=None,
                    script_type=None,
                    script_response_time=None,
                    seq=rec.seq,
                    state=rec.state.name,
                    source_path=str(rec.origin_file),
                )
                orphan.row_type = 'service worker (orphan registration)'
                results.append(orphan)
                orphan_count += 1
        finally:
            ldb_records.close()

        # ScriptCache/ extraction. Sibling directory to Database/; a Chromium
        # simple disk_cache keyed by the resource_id (as ASCII). Lets us
        # recover the actual SW script bytes — including for resources whose
        # LDB rows are now Deleted/PRES: but whose bytes haven't yet been
        # purged from disk.
        script_cache_path = os.path.join(sw_root_path, 'ScriptCache')
        script_count = 0
        if os.path.isdir(script_cache_path):
            log.info(f' - Reading ScriptCache from {script_cache_path}')
            try:
                sc = ccl_chromium_reader.ccl_chromium_cache.ChromiumSimpleFileCache(
                    pathlib.Path(script_cache_path))
            except Exception as e:
                unparsed.source('ScriptCache', f'could not be opened as disk_cache ({e})')
                sc = None
            if sc is not None:
                try:
                    for cache_key in sc.keys():
                        try:
                            resource_id = int(cache_key)
                        except ValueError:
                            # Non-numeric key — not a SW resource entry; skip.
                            continue
                        version_id = resource_to_version.get(resource_id)
                        ldb_url, ldb_sha256 = resource_to_record.get(
                            resource_id, (None, None))
                        scope = version_to_scope.get(version_id) if version_id is not None else None

                        # A given cache key can technically resolve to multiple
                        # entries (hash collisions / stale entries); iterate them.
                        try:
                            bodies = sc.get_cachefile(cache_key)
                            metas = sc.get_metadata(cache_key)
                            infos = sc.get_entry_info(cache_key)
                        except Exception as e:
                            unparsed.record(f'ScriptCache/{cache_key}', f'could not be read ({e})')
                            continue
                        for body, meta, info in zip(bodies, metas, infos):
                            body_sha = hashlib.sha256(body).hexdigest() if body else None
                            sha_match = None
                            if ldb_sha256 and body_sha:
                                sha_match = (body_sha.lower() == ldb_sha256.lower())

                            http_status = None
                            content_type = None
                            response_time = None
                            request_time = None
                            if meta is not None:
                                try:
                                    declarations = list(meta.http_header_declarations)
                                    if declarations:
                                        http_status = declarations[0]
                                except Exception:
                                    pass
                                try:
                                    for hname, hval in meta.http_header_attributes:
                                        if hname.lower() == 'content-type':
                                            content_type = hval
                                            break
                                except Exception:
                                    pass
                                # CachedMetadata.response_time is already a
                                # datetime (Windows epoch == 1601-01-01 means
                                # "not recorded"); only surface real values.
                                if meta.response_time and meta.response_time.year > 1601:
                                    response_time = utils.to_datetime(
                                        meta.response_time, self.timezone)
                                if meta.request_time and meta.request_time.year > 1601:
                                    request_time = utils.to_datetime(
                                        meta.request_time, self.timezone)

                            results.append(Chrome.ServiceWorkerScriptItem(
                                profile=self.profile_path,
                                scope_url=scope,
                                version_id=version_id,
                                resource_id=resource_id,
                                url=ldb_url,
                                http_status=http_status,
                                content_type=content_type,
                                body_size=len(body) if body is not None else None,
                                body_sha256=body_sha,
                                body_sha256_match=sha_match,
                                response_time=response_time,
                                request_time=request_time,
                                source_file=info.source_file if info else None,
                                source_path=os.path.join(script_cache_path,
                                                          info.source_file) if info else script_cache_path,
                            ))
                            script_count += 1
                finally:
                    sc.close()

        # CacheStorage/ extraction. Sibling directory holding per-origin
        # Chromium disk_caches populated by the Web Cache API (caches.put()).
        # Layout: CacheStorage/<origin-hash>/index.txt + <UUID>/ subdirs.
        cache_storage_path = os.path.join(sw_root_path, 'CacheStorage')
        cache_storage_count = 0
        if os.path.isdir(cache_storage_path):
            log.info(f' - Reading CacheStorage from {cache_storage_path}')
            from pyhindsight.lib.proto.content.browser.cache_storage.cache_storage_pb2 import (
                CacheStorageIndex, CacheMetadata, CacheResponse)
            simple_cache_file_cls = ccl_chromium_reader.ccl_chromium_cache.SimpleCacheFile
            for origin_hash_dir in os.listdir(cache_storage_path):
                origin_root = os.path.join(cache_storage_path, origin_hash_dir)
                if not os.path.isdir(origin_root):
                    continue
                index_path = os.path.join(origin_root, 'index.txt')
                if not os.path.isfile(index_path):
                    continue
                idx = CacheStorageIndex()
                try:
                    with open(index_path, 'rb') as f:
                        idx.ParseFromString(f.read())
                except Exception as e:
                    log.warning(f' - Failed to parse {index_path}: {e}')
                    continue

                storage_key = idx.storage_key if idx.HasField('storage_key') \
                    else (idx.origin if idx.HasField('origin') else None)

                for cache_meta in idx.cache:
                    cache_uuid = cache_meta.cache_dir if cache_meta.HasField('cache_dir') else ''
                    if cache_meta.HasField('u16string_name'):
                        try:
                            cache_name = cache_meta.u16string_name.decode('utf-16-le')
                        except UnicodeDecodeError:
                            cache_name = cache_meta.name
                    else:
                        cache_name = cache_meta.name
                    cache_subdir = os.path.join(origin_root, cache_uuid)
                    if not os.path.isdir(cache_subdir):
                        continue
                    try:
                        sc = ccl_chromium_reader.ccl_chromium_cache.ChromiumSimpleFileCache(
                            pathlib.Path(cache_subdir))
                    except Exception as e:
                        log.warning(f' - Could not open {cache_subdir} as disk_cache: {e}')
                        continue
                    try:
                        for cache_key in sc.keys():
                            try:
                                file_names = sc.get_file_for_key(cache_key)
                            except Exception as e:
                                unparsed.record(f'ScriptCache/{cache_key}',
                                              f'could not resolve backing file ({e})')
                                continue
                            for fname in file_names:
                                scf_path = os.path.join(cache_subdir, fname)
                                try:
                                    scf = simple_cache_file_cls(scf_path)
                                    s0 = scf.get_stream_0()
                                    s1 = scf.get_stream_1()
                                    scf.close()
                                except Exception as e:
                                    log.warning(f' - Failed to read {scf_path}: {e}')
                                    continue

                                meta = CacheMetadata()
                                try:
                                    meta.ParseFromString(s0)
                                except Exception as e:
                                    log.warning(
                                        f' - Failed to parse CacheMetadata for {cache_key[:80]}: {e}')
                                    continue

                                entry_time = utils.to_datetime(meta.entry_time, self.timezone) \
                                    if meta.HasField('entry_time') else None
                                response_time = utils.to_datetime(
                                    meta.response.response_time, self.timezone) \
                                    if meta.response.HasField('response_time') else None
                                final_url = meta.response.url_list[-1] if meta.response.url_list else None
                                if final_url == cache_key:
                                    final_url = None  # don't duplicate the URL when it's identical
                                response_mime_type = meta.response.mime_type \
                                    if meta.response.HasField('mime_type') else None
                                body_sha = hashlib.sha256(s1).hexdigest() if s1 else None

                                results.append(Chrome.ServiceWorkerCacheStorageItem(
                                    profile=self.profile_path,
                                    storage_key=storage_key,
                                    origin_hash=origin_hash_dir,
                                    cache_name=cache_name,
                                    cache_uuid=cache_uuid,
                                    request_url=cache_key,
                                    request_method=meta.request.method,
                                    response_status=meta.response.status_code,
                                    response_status_text=meta.response.status_text,
                                    response_type=CacheResponse.ResponseType.Name(
                                        meta.response.response_type),
                                    response_mime_type=response_mime_type,
                                    final_url=final_url,
                                    body_size=len(s1) if s1 is not None else None,
                                    body_sha256=body_sha,
                                    entry_time=entry_time,
                                    response_time=response_time,
                                    source_file=fname,
                                    source_path=scf_path,
                                ))
                                cache_storage_count += 1

                                # Dual-emit to the Timeline as a cache row.
                                # CacheStorage entries are HTTP responses that
                                # JS explicitly chose to cache via caches.put();
                                # response_time is set by Chrome's network stack
                                # and is as reliable as the HTTP cache's
                                # response_time. The distinct row_type warns the
                                # reader that this row reflects a deliberate JS
                                # cache (which may be old precached content),
                                # not an automatic HTTP cache fill.
                                header_pairs = [(h.name, h.value) for h in meta.response.headers]
                                etag_val = ''
                                last_mod_val = ''
                                # Chosen from a dict, as before every value was kept for
                                # output: a name repeated with the same spelling gives its
                                # last value, so keeping repeats in the headers column
                                # does not change which ETag or Last-Modified is analysed.
                                for hname, hval in dict(header_pairs).items():
                                    lname = hname.lower()
                                    if lname == 'etag' and not etag_val:
                                        etag_val = hval
                                    elif lname == 'last-modified' and not last_mod_val:
                                        last_mod_val = hval

                                body_size_val = len(s1) if s1 is not None else 0
                                mime_label = response_mime_type or 'not specified'
                                data_summary = f'{mime_label} ({body_size_val} bytes)'

                                tl_item = WebBrowser.CacheItem(
                                    profile=self.profile_path,
                                    url=cache_key,
                                    title=None,
                                    request_time=response_time,
                                    # The same 'label: value; label: value' form every
                                    # cache row's locations take.
                                    locations=f'cache: {cache_name}; uuid: {cache_uuid}; file: {fname}',
                                    cache_key=cache_key,
                                )
                                tl_item.row_type = 'cache (service worker)'
                                tl_item.data_summary = data_summary
                                tl_item.http_status = f'{meta.response.status_code} ' \
                                    f'{meta.response.status_text}'.strip()
                                # The response was read, so an empty list is a response
                                # with no headers ('{}'), not unrecovered ones ('').
                                tl_item.http_headers_str = utils.format_http_headers(header_pairs)
                                tl_item.etag = etag_val
                                # Same digest already computed for the Storage row above,
                                # so the Timeline's Body SHA256 column covers every cache
                                # row with a body rather than only the HTTP cache ones.
                                #
                                # Recorded unconditionally, unlike the HTTP cache:
                                # CacheStorage holds the body the Cache API was handed,
                                # already decoded, while keeping the original response
                                # headers, so its content-encoding describes the wire form
                                # and not these bytes. Measured across the test corpus: of
                                # 3,230 entries declaring an encoding, no gzip one (1,688)
                                # begins with the gzip magic and no brotli one (1,542)
                                # decompresses; all hold readable content.
                                tl_item.body_sha256 = body_sha
                                tl_item.last_modified = last_mod_val
                                tl_item.source_item = utils.relpath(
                                    scf_path, self.profile_path)
                                self.parsed_artifacts.append(tl_item)
                    finally:
                        sc.close()

        log.info(f' - Parsed {registration_count} registration records, '
                 f'{resource_count} resource records, {user_data_count} user-data records, '
                 f'{orphan_count} orphan registrations, {script_count} script bodies, '
                 f'{cache_storage_count} cache storage entries')
        self.parsed_storage.extend(results)
        return unparsed.result(len(results))

    def _describe_cache_response(self, item, metadata):
        """Copy what a cached response's metadata says about the response onto the item.

        These are the facts the metadata holds and no other field does. The certificates
        themselves are not kept: written out they were most of a JSONL file, and a
        fingerprint identifies a certificate as well as its bytes do.
        """
        item.http_status = '; '.join(sorted(metadata.http_header_declarations)) or None
        # ccl keeps the address only under private names, with no accessor.
        item.server_ip = getattr(metadata, '_host_address', None) or None
        item.server_port = getattr(metadata, '_host_port', None) or None
        # A zero time decodes as the Windows epoch, 1601-01-01: not recorded, as the
        # ScriptCache path also treats it.
        if metadata.response_time is not None and metadata.response_time.year > 1601:
            item.response_time = utils.to_datetime(
                metadata.response_time.replace(tzinfo=datetime.timezone.utc), self.timezone)
        certs = [hashlib.sha256(cert).hexdigest() for cert in metadata.certs]
        item.cert_sha256 = certs or None

    def get_cache(self, path, dir_name, row_type=None):
        # Set up empty return array
        results = []
        unparsed = ParseFailures(dir_name)

        cache_path_to_parse = pathlib.Path(path, dir_name)
        log.info(f'Cache items from {cache_path_to_parse}:')
        profile = ccl_chromium_reader.ChromiumProfileFolder(
            path=pathlib.Path(path), cache_folder=cache_path_to_parse, missing_data_ok=True)
        log.info(f' - Using ccl_chromium_cache v{ccl_chromium_reader.ccl_chromium_cache.__version__} (ccl_chromium_reader {CCL_CHROMIUM_READER_COMMIT[:12]})')

        cache_display_name = dir_name
        if dir_name == 'Cache_Data':
            cache_display_name = 'Cache'

        # Using any() - returns True if directory has any contents
        if not any(pathlib.Path(cache_path_to_parse).iterdir()):
            log.info(' - Cache path is empty')
            return 0

        # Decompressed below, to keep the MD5 of the body as sent for ETag checks.
        cache_items = iterate_cache_entries(profile, decompress=False)
        # Relative to the profile only when the cache is inside it. A cache given with
        # --cache can be anywhere, even on another drive, where relpath() would raise.
        # Anywhere else it is named in full: a relative path given here would be relative
        # to the working directory, not the profile, and name the wrong place.
        cache_dir = os.path.join(path, dir_name)
        source_item = (utils.relpath_inside(cache_dir, self.profile_path)
                       or os.path.abspath(cache_dir))
        unhashed_bodies = 0
        oversized_bodies = 0
        # Decoded bodies stay in memory until the run ends, so a limit on each one is
        # not a limit on all of them: a thousand small entries that each expand to just
        # under it add up. This is how much larger than their stored size the bodies
        # of this cache may still become.
        expansion_left = body_decoder.MAX_CACHE_EXPANSION
        over_budget_bodies = 0
        untimed_entries = 0
        phantom_locations = 0
        recovered_entries = 0

        # The files this cache directory actually holds, so a location can be checked
        # before it is reported as one.
        try:
            present_files = {entry.name for entry in os.scandir(cache_path_to_parse)}
        except OSError:
            present_files = set()

        def describe_locations(entry):
            """Say where an entry's metadata and body live, naming only files that exist.

            ccl renders a blockfile address itself, and an uninitialized address comes
            back as external file 'f_000000' at offset 0: a null Addr has
            is_initialized False but still reports file_type EXTERNAL and file number 0,
            and _get_location never checks the flag. Chromium never allocates external
            file 0, so that name points at a file that has never existed. A path in the
            output is an invitation to go and look at it, and a phantom one cannot be
            told from a real one, so locations that do not resolve are left out.

            Checking presence rather than special-casing 'f_000000' also covers a cache
            directory that has been partially collected.
            """
            nonlocal phantom_locations
            described = []
            for stream, label in enumerate(('metadata', 'data')):
                location = getattr(entry, f'{label}_location', None)
                file_name = getattr(location, 'file_name', None)
                if not file_name:
                    continue
                if file_name not in present_files:
                    phantom_locations += 1
                    continue
                offset = getattr(location, 'offset', None)
                # ccl doesn't read a recovered entry's blocks if a live entry uses them now. Ask it,
                # as a stream can also be missing because it was empty.
                reused = False
                if getattr(location, 'was_recovered', False):
                    cache = profile._cache
                    reused = cache._is_used_by_live_entry(cache[entry.key].data_addrs[stream])
                described.append(
                    f'{label}: {file_name}' + (f' @ {offset}' if offset else '')
                    + (' (since reused)' if reused else ''))
            return '; '.join(described)

        try:
            for entry_key, cache_item, read_error in cache_items:
                if read_error is not None:
                    unparsed.record(getattr(entry_key, 'url', None) or '<unknown key>',
                                    f'cache entry could not be read ({utils.describe_exception(read_error)})')
                    continue
                cache_key = getattr(cache_item, 'key', None)
                if cache_key is None:
                    # Without a key there is no URL either, so nothing identifies what
                    # was cached. This one really cannot be reported.
                    unparsed.record('<unknown key>', 'cache entry has no key')
                    continue

                # Deleted or evicted: the entry is still in the cache's files, but its index
                # no longer leads to it.
                was_recovered = getattr(cache_item.metadata_location, 'was_recovered', False)
                # ccl's stand-in for the key of a recovered entry whose key was overwritten.
                key_is_lost = was_recovered and cache_key.raw_key.startswith('RECOVERED_CACHEKEY_')
                url = '' if key_is_lost else cache_key.url

                metadata = cache_item.metadata
                if not metadata:
                    # No metadata means no fetch time and no headers, but the URL lives on
                    # the key, not in the metadata, and a cache entry is evidence that the
                    # resource was cached whether or not its time survived. The row is
                    # kept untimed rather than dropped: the Timeline sorts untimed
                    # artifacts last and JSONL labels them 'Not a time', so an absent time
                    # is reported as absent instead of being invented or losing the URL.
                    untimed_entries += 1

                try:
                    data, was_decompressed, encoded_md5 = cache_item.data, False, None
                    if data is not None and metadata is not None:
                        content_encoding = (metadata.get_attribute('content-encoding') or [''])[0]
                        # Decoded here and not by ccl, whose decoders put no limit on
                        # how much a body may expand to. See content_encoding.py.
                        body_limit = body_decoder.MAX_DECODED_SIZE
                        allowed = min(body_limit, len(data) + expansion_left)
                        try:
                            decoded = body_decoder.decode(data, content_encoding, max_size=allowed)
                        except body_decoder.NotDecodable:
                            decoded = None
                        except body_decoder.DecodedSizeExceeded as e:
                            decoded = None
                            if allowed == body_limit:
                                oversized_bodies += 1
                                log.warning(f' - Cached body of {cache_key.url} was not decoded: its '
                                            f'{len(data)} bytes of {e.encoding} expand to more than '
                                            f'{e.limit} bytes')
                            else:
                                # Not named one by one: once the allowance is spent this
                                # can be every body left in the cache.
                                over_budget_bodies += 1
                        if decoded is not None:
                            expansion_left -= max(0, len(decoded) - len(data))
                            was_decompressed, data = True, decoded
                            encoded_md5 = hashlib.md5(cache_item.data, usedforsecurity=False).hexdigest()

                    parsed_item = WebBrowser.CacheItem(
                        profile=self.profile_path, url=url,
                        request_time=utils.to_datetime(
                            metadata.request_time.replace(tzinfo=datetime.timezone.utc),
                            self.timezone) if metadata else None,
                        locations=describe_locations(cache_item),
                        cache_key=None if key_is_lost else cache_key.raw_key,
                        metadata=metadata, data=data, title=None)
                    parsed_item.isolation_key_top_frame_site = getattr(
                        cache_key, 'isolation_key_top_frame_site', None)
                    parsed_item.isolation_key_variable_part = getattr(
                        cache_key, 'isolation_key_variable_part', None)
                    if metadata:
                        self._describe_cache_response(parsed_item, metadata)
                    parsed_item.encoded_md5 = encoded_md5

                    parsed_item.row_type = cache_row_type(row_type, was_recovered)
                    parsed_item.data_summary = parsed_item.create_data_summary()
                    parsed_item.stringify_http_headers()
                    parsed_item.etag = (metadata.get_attribute("etag") or [""])[0] if metadata else ''
                    parsed_item.last_modified = (metadata.get_attribute("last-modified") or [""])[0] if metadata else ''
                    # The body is already in memory (omit_cached_data=False), so this costs
                    # no extra reads.
                    parsed_item.hash_body(was_decompressed)
                except Exception as e:
                    # One entry's bad value is that entry's problem, not the directory's.
                    unparsed.record(cache_key.url, f'cache entry could not be parsed ({utils.describe_exception(e)})')
                    continue
                if cache_item.data and parsed_item.body_sha256 is None:
                    # Body present but left unhashed because it could not be decoded. An
                    # empty hash cell otherwise reads as "no body", so count them.
                    unhashed_bodies += 1
                parsed_item.source_item = source_item
                recovered_entries += was_recovered

                results.append(parsed_item)

        except Exception as e:
            # Reaching here means the cache itself (its index or key list) could not be
            # walked, not one entry. Keep whatever was read before it failed.
            log.error(f' - Exception parsing Cache items: {e}', exc_info=True)
            if not results:
                return None
            unparsed.source(source_item, f'cache stopped being readable part way through ({utils.describe_exception(e)})')
        finally:
            # Ends the walk now if it stopped early, which closes the cache's files.
            cache_items.close()

        # A simple cache file ccl could not open (truncated or zeroed) is left out of its
        # index, so its entry never reaches the walk above. ccl lists those files instead
        # of failing the whole cache; report each so the artifact shows as partial.
        for file_name, reason in getattr(getattr(profile, '_cache', None), 'skipped_files', ()):
            unparsed.record(file_name, f'cache file could not be opened ({reason})')

        if recovered_entries:
            log.info(f' - {recovered_entries} of {len(results)} cache entries were recovered: they are '
                     f'still in the cache files, but its index no longer leads to them')

        if phantom_locations:
            log.info(f' - {phantom_locations} cache locations named a file not present in '
                     f'{dir_name} and were omitted; ccl reports an uninitialized address '
                     f'as external file f_000000')

        if untimed_entries:
            log.info(f' - {untimed_entries} cache entries had no metadata; their URL and '
                     f'body are reported but they carry no request time or headers')

        if unhashed_bodies:
            log.warning(f' - {unhashed_bodies} cached bodies were not hashed; their '
                        f'content-encoding could not be decoded, so the bytes on disk '
                        f'are not the resource')

        if oversized_bodies:
            log.warning(f' - {oversized_bodies} of those were left encoded because of how '
                        f'much they expand to; each is named above. A body that small on '
                        f'disk and that large decoded is unusual')

        if over_budget_bodies:
            log.warning(f' - {over_budget_bodies} of those were left encoded because the '
                        f'bodies decoded before them had already grown by '
                        f'{body_decoder.MAX_CACHE_EXPANSION} bytes in total, the most '
                        f'allowed for one cache')

        self.parsed_artifacts.extend(results)
        return unparsed.result(len(results))

    def get_unified_extension_data(self, path, dir_name):
        results = []
        unparsed = ParseFailures(dir_name)

        # Grab file list of input directory
        ldb_path = os.path.join(path, dir_name)
        log.info(f'{dir_name}:')
        log.info(f' - Reading from {ldb_path}')
        log.info(f' - Using ccl_leveldb v{ccl_chromium_reader.storage_formats.ccl_leveldb.__version__} (ccl_chromium_reader {CCL_CHROMIUM_READER_COMMIT[:12]})')

        if not os.path.isdir(ldb_path):
            log.error(f' - {ldb_path} is not a directory')
            return None

        ldb_file_listing = os.listdir(ldb_path)
        log.debug(f' - {len(ldb_file_listing)} files in {dir_name} directory')

        ldb_records = None

        try:
            ldb_records = ccl_chromium_reader.storage_formats.ccl_leveldb.RawLevelDb(pathlib.Path(ldb_path))
        except ValueError as e:
            log.warning(f' - Error reading records ({e}); possible LevelDB corruption')
            return None

        # For the 'Extension Scripts' StateStore, capture the latest (highest-seq,
        # non-deleted) 'dynamic_scripts' value per extension for the live merge, and ALSO
        # every physical record version (older seqs + deletion tombstones) so superseded /
        # removed dynamic scripts can be recovered. The '<ext_id>.dynamic_scripts'
        # StateStore key is scripting::kRegisteredScriptsStorageKey ("dynamic_scripts").
        # From https://source.chromium.org/chromium/chromium/src/+/main:extensions/browser/scripting_constants.h
        dynamic_scripts_raw = {}    # ext_id -> (seq, json_value)  -- current/live
        dynamic_scripts_all = []    # [(ext_id, seq, state, value)] -- every recoverable record

        if ldb_records:
            for record in utils.iterate_leveldb_records(ldb_records, unparsed):
                # Keys and values are UTF-8 JSON when intact. Bytes that aren't (a
                # damaged file, where ccl reads on past a bad block) are kept as \xNN
                # escapes so the row stays and shows what is on disk.
                user_key = record.user_key.decode('utf-8', 'backslashreplace')
                ext_id = None
                ext_name = ""
                m = re.fullmatch(r'([a-p]{32})\.(.*)$', user_key)
                if m:
                    ext_id = m.group(1)
                    user_key = m.group(2)

                if ext_id:
                    ext_name = self.get_extension_name_from_id(ext_id)

                parsed = Chrome.ExtensionStorageItem(
                    profile=self.profile_path, extension_id=ext_id, extension_name=ext_name, key=user_key, value=record.value.decode('utf-8', 'backslashreplace'),
                    seq=record.seq, state=record.state.name, source_path=str(record.origin_file), offset=record.offset,
                    was_compressed=record.was_compressed)
                parsed.row_type = dir_name.lower()

                results.append(parsed)

                if dir_name == 'Extension Scripts' and ext_id and user_key == 'dynamic_scripts':
                    dynamic_scripts_all.append((ext_id, record.seq, record.state.name, parsed.value))
                    if record.state.name != 'Deleted':
                        prior = dynamic_scripts_raw.get(ext_id)
                        if prior is None or record.seq > prior[0]:
                            dynamic_scripts_raw[ext_id] = (record.seq, parsed.value)

            ldb_records.close()

        if dynamic_scripts_raw:
            self._merge_dynamic_scripts(dynamic_scripts_raw)
        if dynamic_scripts_all:
            self._carve_dynamic_scripts(dynamic_scripts_all)

        self.parsed_extension_data.extend(results)
        return unparsed.result(len(results))

    def get_dnr_extension_rules(self, path, dir_name):
        """Parse declarativeNetRequest DYNAMIC rules from
        ``<profile>/DNR Extension Rules/<ext_id>/rules.json``.
        """
        results = []
        unparsed = ParseFailures('DNR Extension Rules')
        dnr_path = os.path.join(path, dir_name)
        log.info(f'{dir_name}:')
        log.info(f' - Reading from {dnr_path}')

        if not os.path.isdir(dnr_path):
            log.error(f' - {dnr_path} is not a directory')
            return None

        for ext_id in sorted(os.listdir(dnr_path)):
            ext_dir = os.path.join(dnr_path, ext_id)
            if not os.path.isdir(ext_dir):
                continue

            ext_name = self.get_extension_name_from_id(ext_id)
            rules_json = os.path.join(ext_dir, 'rules.json')
            if not os.path.isfile(rules_json):
                # The indexed flatbuffer can exist without a JSON copy; flag it so the
                # omission is visible rather than silently skipped.
                if os.path.isfile(os.path.join(ext_dir, 'rules.fbs')):
                    log.warning(f' - {ext_id}: rules.fbs present but no rules.json '
                                f'(flatbuffer decode not yet supported)')
                continue

            try:
                with open(rules_json, encoding='utf-8', errors='replace') as f:
                    rules = json.load(f)
            except (OSError, json.JSONDecodeError) as e:
                unparsed.source(rules_json, f'unreadable ({e})')
                continue

            if not isinstance(rules, list):
                log.warning(f' - Unexpected rules.json shape for {ext_id} (not a list)')
                continue

            for rule in rules:
                if not isinstance(rule, dict):
                    continue
                # The extension-assigned rule id (rule['id']) is the only key-like value
                # in rules.json; surface it bare (the file itself is a flat JSON array
                # with no real on-disk keys).
                rule_id = rule.get('id')
                parsed = Chrome.ExtensionStorageItem(
                    profile=self.profile_path, extension_id=ext_id, extension_name=ext_name,
                    key='' if rule_id is None else str(rule_id),
                    value=json.dumps(rule, sort_keys=True),
                    state='Live', source_path=rules_json)
                parsed.row_type = dir_name.lower()
                results.append(parsed)

        self.parsed_extension_data.extend(results)
        return unparsed.result(len(results))

    @staticmethod
    def _normalize_dynamic_script(entry):
        """Normalize a dynamically-registered script (Extension Scripts StateStore) to the
        same shape as a manifest content_scripts block. Dynamic scripts use camelCase keys
        and list their files as {'file': ...} / {'code': ...} objects, unlike the manifest.

        Field schema (id, matches, excludeMatches, js, css, runAt, allFrames, world,
        matchOriginAsFallback) from the chrome.scripting / chrome.userScripts API:
        From https://source.chromium.org/chromium/chromium/src/+/main:extensions/common/api/scripting.idl
        The 'source' value (USER_SCRIPT / DYNAMIC_CONTENT_SCRIPT) is the serialized
        UserScript::Source:
        From https://source.chromium.org/chromium/chromium/src/+/main:extensions/common/user_script.h
        """
        def file_list(items):
            out = []
            for it in items or []:
                if isinstance(it, dict):
                    out.append(it.get('file') or ('(inline code)' if 'code' in it else ''))
                else:
                    out.append(it)
            return [x for x in out if x]

        return {
            'id': entry.get('id'),
            'matches': entry.get('matches', []) or [],
            'exclude_matches': entry.get('excludeMatches') or entry.get('exclude_matches') or [],
            'run_at': entry.get('runAt') or entry.get('run_at'),
            'all_frames': entry.get('allFrames', entry.get('all_frames')),
            'world': entry.get('world'),
            'js': file_list(entry.get('js')),
            'css': file_list(entry.get('css')),
            # 'USER_SCRIPT' for chrome.userScripts, else a dynamic content script.
            'kind': entry.get('source') or 'DYNAMIC_CONTENT_SCRIPT',
        }

    @staticmethod
    def _extract_json_objects(text):
        """Best-effort recovery of top-level {...} objects from a (possibly truncated)
        JSON value, ignoring braces inside strings. Used to salvage individual scripts
        from partial LevelDB records the json parser can't load whole."""
        objects = []
        depth = 0
        start = None
        in_string = False
        escape = False
        for i, ch in enumerate(text):
            if in_string:
                if escape:
                    escape = False
                elif ch == '\\':
                    escape = True
                elif ch == '"':
                    in_string = False
                continue
            if ch == '"':
                in_string = True
            elif ch == '{':
                if depth == 0:
                    start = i
                depth += 1
            elif ch == '}':
                if depth > 0:
                    depth -= 1
                    if depth == 0 and start is not None:
                        objects.append(text[start:i + 1])
                        start = None
        return objects

    @staticmethod
    def _parse_dynamic_scripts_value(value):
        """Parse a dynamic_scripts record value into a list of script entries.
        Returns (entries, partial) where partial=True when the value could not be parsed
        as whole JSON and individual objects were salvaged instead."""
        try:
            data = json.loads(value)
            if isinstance(data, list):
                return data, False
            if isinstance(data, dict):
                return [data], False
            return [], False
        except (ValueError, TypeError):
            entries = []
            for frag in Chrome._extract_json_objects(value or ''):
                try:
                    entries.append(json.loads(frag))
                except (ValueError, TypeError):
                    continue
            return entries, True

    @staticmethod
    def _dynamic_script_sig(s):
        """Signature for de-duplicating recovered scripts against the live set and each
        other (independent of key ordering / list ordering)."""
        return (
            s.get('kind'), s.get('id'), s.get('run_at'), bool(s.get('all_frames')),
            s.get('world'),
            tuple(sorted(s.get('matches') or [])),
            tuple(sorted(s.get('exclude_matches') or [])),
            tuple(sorted(s.get('js') or [])),
            tuple(sorted(s.get('css') or [])),
        )

    def _get_or_create_extension(self, ext_id):
        ext = self._extensions_by_id.get(ext_id)
        if ext is None:
            ext = Chrome.BrowserExtension(
                profile=os.path.split(self.profile_path)[1], ext_id=ext_id, name=None,
                description=None, version=None, permissions=None, manifest=None)
            self._extensions_by_id[ext_id] = ext
        return ext

    def _merge_dynamic_scripts(self, dynamic_scripts_raw):
        merged = 0
        for ext_id, (_seq, value) in dynamic_scripts_raw.items():
            entries, partial = self._parse_dynamic_scripts_value(value)
            if not entries:
                continue
            ext = self._get_or_create_extension(ext_id)
            scripts = []
            for e in entries:
                if not isinstance(e, dict):
                    continue
                s = self._normalize_dynamic_script(e)
                if partial:
                    s['partial'] = True
                scripts.append(s)
            ext.dynamic_scripts = scripts
            merged += len(scripts)
        if merged:
            self._rebuild_installed_extensions()
            log.info(f' - Merged {merged} dynamically-registered script(s) into extension records')

    def _carve_dynamic_scripts(self, records):
        """Recover dynamic scripts from every physical 'dynamic_scripts' record (older
        sequence numbers and deletion tombstones), keeping those not present in the current
        live set -- i.e. scripts that were registered at some point and later removed."""
        # Signatures already represented in the live set, per extension.
        live_sigs = {}
        for ext_id, ext in self._extensions_by_id.items():
            live_sigs[ext_id] = {self._dynamic_script_sig(s)
                                 for s in (getattr(ext, 'dynamic_scripts', None) or [])}

        recovered = {}  # ext_id -> {sig: script}
        for ext_id, _seq, state, value in records:
            entries, partial = self._parse_dynamic_scripts_value(value)
            for e in entries:
                if not isinstance(e, dict):
                    continue
                s = self._normalize_dynamic_script(e)
                sig = self._dynamic_script_sig(s)
                if sig in live_sigs.get(ext_id, set()):
                    continue  # still registered; shown as a live row already
                slot = recovered.setdefault(ext_id, {})
                if sig not in slot:
                    s['partial'] = partial
                    s['recovered_state'] = state
                    slot[sig] = s

        count = 0
        for ext_id, slot in recovered.items():
            if not slot:
                continue
            ext = self._get_or_create_extension(ext_id)
            ext.historical_dynamic_scripts = list(slot.values())
            count += len(slot)
        if count:
            self._rebuild_installed_extensions()
            log.info(f' - Recovered {count} historical/removed dynamic script(s) from superseded records')

    def get_partitioned_extension_data(self, path, dir_name):
        results = []
        unparsed = ParseFailures('extension storage')
        any_failed = False

        # Grab file list of input directory
        top_path = os.path.join(path, dir_name)
        log.info(f'{dir_name}:')
        log.info(f' - Reading from {top_path}')
        if not os.path.isdir(top_path):
            log.error(f' - {top_path} is not a directory')
            return None

        top_file_listing = os.listdir(top_path)

        # Only process directories with the expected naming convention
        # (Chrome extension IDs are 32 chars in a-p: the first 128 bits of a
        # SHA-256 of the extension's public key, with hex digits 0-f remapped to a-p)
        ext_id_re = re.compile(r'^([a-p]{32})$')
        ext_listing = [str(x) for x in top_file_listing if ext_id_re.match(x)]
        log.debug(f' - {len(ext_listing)} files in {dir_name} directory will be processed: {str(ext_listing)}')

        for ext_id in ext_listing:
            # Grab file list of input directory
            ldb_path = os.path.join(path, dir_name, ext_id)
            log.info(f'{dir_name}:')
            log.info(f' - Reading from {ldb_path}')
            log.info(f' - Using ccl_leveldb v{ccl_chromium_reader.storage_formats.ccl_leveldb.__version__} (ccl_chromium_reader {CCL_CHROMIUM_READER_COMMIT[:12]})')

            if not os.path.isdir(ldb_path):
                unparsed.source(ldb_path, 'not a directory')
                continue

            ldb_file_listing = os.listdir(ldb_path)
            log.debug(f' - {len(ldb_file_listing)} files in {dir_name} directory')

            ldb_records = None

            try:
                ldb_records = ccl_chromium_reader.storage_formats.ccl_leveldb.RawLevelDb(pathlib.Path(ldb_path))
            except ValueError as e:
                unparsed.source(ldb_path, f'possible LevelDB corruption ({e})')

            if ldb_records:
                for record in utils.iterate_leveldb_records(ldb_records, unparsed):
                    user_key = record.user_key.decode('utf-8', 'backslashreplace')
                    parsed = Chrome.ExtensionStorageItem(
                        profile=self.profile_path, extension_id=ext_id, extension_name=self.get_extension_name_from_id(ext_id), key=user_key, value=record.value.decode('utf-8', 'backslashreplace'),
                        seq=record.seq, state=record.state.name, source_path=str(record.origin_file),
                        offset=record.offset, was_compressed=record.was_compressed)
                    parsed.row_type = dir_name.lower()

                    results.append(parsed)

                ldb_records.close()

        self.parsed_extension_data.extend(results)
        # Whatever parsed is still emitted, and the count is kept: reporting the whole
        # artifact as failed used to discard a usable count because one store of many
        # was corrupt.
        return unparsed.result(len(results))

    @staticmethod
    def parse_ls_ldb_record(record):
        """
        From https://cs.chromium.org/chromium/src/components/services/storage/dom_storage/local_storage_impl.cc:

        // LevelDB database schema
        // =======================
        //
        // Version 1 (in sorted order):
        //   key: "VERSION"
        //   value: "1"
        //
        //   key: "META:" + <url::Origin 'origin'>
        //   value: <LocalStorageOriginMetaData serialized as a string>
        //
        //   key: "_" + <url::Origin> 'origin'> + '\x00' + <script controlled key>
        //   value: <script controlled value>
        """
        parsed = {
            'seq': record['seq'],
            'state': record['state'],
            'origin_file': record['origin_file']
        }

        if record['key'].startswith('META:'.encode('utf-8')):
            parsed['record_type'] = 'META'
            parsed['origin'] = record['key'][5:].decode()
            parsed['key'] = record['key'][5:].decode()

            # From https://cs.chromium.org/chromium/src/components/services/storage/dom_storage/
            #   local_storage_database.proto:
            # message LocalStorageOriginMetaData
            #   required int64 last_modified = 1;
            #   required uint64 size_bytes = 2;
            # TODO: consider redoing this using protobufs
            if record['value'].startswith(b'\x08'):
                ptr = 1
                last_modified, bytes_read = utils.read_varint(record['value'][ptr:])
                size_bytes, _ = utils.read_varint(record['value'][ptr + bytes_read:])
                parsed['value'] = f'Last modified: {last_modified}; size: {size_bytes}'
            return parsed

        elif record['key'] == b'VERSION':
            return

        elif record['key'].startswith(b'_'):
            parsed['record_type'] = 'entry'
            try:
                parsed['origin'], parsed['key'] = record['key'][1:].split(b'\x00', 1)
                parsed['origin'] = parsed['origin'].decode()

                if parsed['key'].startswith(b'\x01'):
                    parsed['key'] = parsed['key'].lstrip(b'\x01').decode()

                elif parsed['key'].startswith(b'\x00'):
                    parsed['key'] = parsed['key'].lstrip(b'\x00').decode('utf-16')

            except Exception as e:
                log.error("Origin/key parsing error: {}".format(e))
                return

            try:
                if record['value'].startswith(b'\x01'):
                    parsed['value'] = record['value'].lstrip(b'\x01').decode('utf-8', errors='replace')

                elif record['value'].startswith(b'\x00'):
                    parsed['value'] = record['value'].lstrip(b'\x00').decode('utf-16', errors='replace')

                elif record['value'].startswith(b'\x08'):
                    parsed['value'] = record['value'].lstrip(b'\x08').decode()

                elif record['value'] == b'':
                    parsed['value'] = ''

            except Exception as e:
                log.error(f'Value parsing error: {e}')
                return

        for item in parsed.values():
            assert not isinstance(item, bytes)

        return parsed

    def build_logical_fs_path(self, node, parent_path=None):
        if not parent_path:
            parent_path = []

        parent_path.append(node['name'])
        node['path'] = parent_path
        for child_node in node['children'].values():
            self.build_logical_fs_path(child_node, parent_path=list(node['path']))

    def flatten_nodes_to_list(self, output_list, node):
        output_row = {
            'type': node['type'],
            'origin': node['path'][0],
            'logical_path': '\\'.join(node['path'][1:]),
            'local_path': node['fs_path'],
            'seq': node['seq'],
            'state': node['state'],
            'source_path': node['source_path'],
            'file_exists': node.get('file_exists'),
            'file_size': node.get('file_size'),
            'magic_results': node.get('magic_results'),
            'file_sha256': node.get('file_sha256')
        }

        if node.get('modification_time'):
            output_row['modification_time'] = utils.to_datetime(node['modification_time'])

        output_list.append(output_row)
        for child_node in node['children'].values():
            self.flatten_nodes_to_list(output_list, child_node)

    @staticmethod
    def describe_file_contents(file_path, preview_length=16):
        """Say what a file that could not be decoded holds: its size, first bytes and type.

        A JSON or UTF-8 error on a profile file usually means it is empty, zero-filled
        or not JSON at all, which is a finding about the evidence (wiped, carved,
        overwritten) rather than a parser failure. This lets the log tell those apart.
        """
        if os.path.isdir(file_path):
            # getsize() returns 0 for a directory on Windows, which would read as an empty file.
            return 'path is a directory, not a file'
        try:
            file_size = os.path.getsize(file_path)
            if not file_size:
                return 'file is 0 bytes'
            with open(file_path, 'rb') as f:
                preview = f.read(preview_length)
                leading_nulls = None
                if not preview.strip(b'\x00'):
                    # Count how far the nulls go: a file zeroed only at the start is a
                    # different finding from one that is null throughout.
                    leading_nulls = len(preview)
                    while True:
                        chunk = f.read(65536)
                        if not chunk:
                            break
                        rest = chunk.lstrip(b'\x00')
                        leading_nulls += len(chunk) - len(rest)
                        if rest:
                            break
        except OSError as e:
            return f'file could not be read: {e}'

        # puremagic matches a run of nulls to some format or other, which would only
        # mislead, so it is skipped when the file starts with nulls.
        if leading_nulls is not None:
            if leading_nulls >= file_size:
                return f'file is {file_size} bytes, all null bytes'
            return f'file is {file_size} bytes, first {leading_nulls} bytes are null'

        description = f'file is {file_size} bytes, starting {preview.hex(" ")}'
        try:
            candidates = puremagic.magic_file(file_path)
        except (puremagic.PureError, ValueError, OSError):
            candidates = None
        if candidates:
            best = candidates[0]
            description += f', identified as {best.name or best.mime_type} ({best.confidence:.0%})'
        else:
            description += ', not identified'
        return description

    @staticmethod
    def get_local_file_info(file_path):
        """Describe a File System API backing file: existence, size, type and SHA-256.

        These are real files a site stored on disk, so the hash is what makes one
        comparable to anything outside the profile (a known-file set, a copy recovered
        elsewhere). Empty files are left unhashed: the digest of no bytes identifies
        nothing, and a constant appearing throughout the output reads as a finding.
        """
        file_size, magic_results, file_sha256 = None, None, None
        exists = os.path.isfile(file_path)

        if exists:
            file_size = os.stat(file_path).st_size

        if file_size:
            file_sha256 = utils.sha256_file(file_path)
            magic_candidates = puremagic.magic_file(file_path)
            if magic_candidates:
                for magic_candidate in magic_candidates:
                    if magic_candidate.mime_type != '':
                        magic_results = f'{magic_candidate.mime_type} ({magic_candidate.confidence:.0%})'
                        break
                    else:
                        magic_results = f'{magic_candidate.name} ({magic_candidate.confidence:.0%})'

        return exists, file_size, magic_results, file_sha256

    def get_file_system(self, path, dir_name):

        result_list = []
        unparsed = ParseFailures('File System')
        result_count = 0

        # Grab listing of 'File System' directory
        log.info('File System:')
        fs_root_path = os.path.join(path, dir_name)
        log.info(f' - Reading from {fs_root_path}')
        if not os.path.isdir(fs_root_path):
            log.error(f' - {fs_root_path} is not a directory')
            return None

        fs_root_listing = os.listdir(fs_root_path)
        log.debug(f' - {len(fs_root_listing)} files in File System directory: {str(fs_root_listing)}')

        # 'Origins' is a LevelDB that holds the mapping for each of the [000, 001, 002, ... ] dirs to
        # web origin (https_www.google.com_0)
        if 'Origins' in fs_root_listing:
            ldb_path = os.path.join(fs_root_path, 'Origins')
            origins = utils.get_ldb_records(ldb_path, unparsed, 'ORIGIN:')
            for origin in origins:
                origin_domain = origin['key'].decode()
                origin_id = origin['value'].decode()
                origin_root_path = os.path.join(fs_root_path, origin_id)

                # Each Origin can have a temporary (t) and persistent (p) storage section.
                # Process each separately as they have independent file_id numbering.
                for fs_type in ['t', 'p']:
                    fs_type_path = os.path.join(origin_root_path, fs_type)
                    if not os.path.isdir(fs_type_path):
                        continue

                    log.debug(f' - Found \'{fs_type}\' data directory for origin {origin_domain}')

                    # Within each storage section is a 'Paths' leveldb, which holds the logical structure
                    # relationship between the files stored in this section.
                    fs_paths_path = os.path.join(fs_type_path, 'Paths')
                    if not os.path.isdir(fs_paths_path):
                        continue

                    # Initialize data structures for this fs_type (each has independent file_id numbering)
                    node_tree = {}
                    backing_files = {}
                    path_nodes = {
                        '0': {
                            'name': origin_domain, 'origin_id': origin_id, 'type': 'origin',
                            'fs_path': os.path.join('File System', origin_id),
                            'seq': origin['seq'], 'state': origin['state'],
                            'source_path': origin['origin_file'], 'children': {}
                        }
                    }

                    # The 'Paths' ldbs can have entries of four different types:
                    # // - ("CHILD_OF:|parent_id|:<name>", "|file_id|"),
                    # // - ("LAST_FILE_ID", "|last_file_id|"),
                    # // - ("LAST_INTEGER", "|last_integer|"),
                    # // - ("|file_id|", "pickled FileInfo")
                    # // where FileInfo has |parent_id|, |data_path|, |name| and |modification_time|
                    # from cs.chromium.org/chromium/src/storage/browser/file_system/sandbox_directory_database.cc

                    path_items = utils.get_ldb_records(fs_paths_path, unparsed)

                    # Loop over records looking for "file_id" records to build backing_files dict. We skip
                    # deleted records here, as deleted "file_id" records aren't useful. We'll loop over this
                    # again below to get the "CHILD_OF" records, as they might be out of order due to deletions.
                    for item in path_items:
                        # Deleted records have no value
                        if item['value'] == b'':
                            continue

                        # This will find keys that start with a number, rather than letter (ASCII code),
                        # which only matches "file_id" items (from above list of four types).
                        if item['key'][0] < 58:
                            overall_length, ptr = utils.read_int32(item['value'], 0)
                            parent_id, ptr = utils.read_int64(item['value'], ptr)
                            backing_file_path, ptr = utils.read_string(item['value'], ptr)
                            name, ptr = utils.read_string(item['value'], ptr)
                            mod_time, ptr = utils.read_int64(item['value'], ptr)

                            # Held in a local rather than re-subscripted below: the only
                            # *read* of backing_files[...] should be the guarded lookup
                            # in the CHILD_OF pass, where the key may not exist.
                            backing_file = {
                                'modification_time': mod_time,
                                'seq': item['seq'],
                                'state': item['state'],
                                'source_path': item['origin_file']
                            }
                            backing_files[item['key'].decode()] = backing_file

                            path_parts = re.split(r'[/\\]', backing_file_path)
                            # Need at least two segments to index [0] and [1]; a
                            # single-segment (or empty) path falls through to the else
                            # branch, which joins the path as-is.
                            if len(path_parts) >= 2:
                                normalized_backing_file_path = os.path.join(
                                    path_nodes['0']['fs_path'], fs_type, path_parts[0], path_parts[1])
                                file_exists, file_size, magic_results, file_sha256 = self.get_local_file_info(
                                           os.path.join(self.profile_path, normalized_backing_file_path))
                                backing_file['file_exists'] = file_exists
                                backing_file['file_size'] = file_size
                                backing_file['magic_results'] = magic_results
                                backing_file['file_sha256'] = file_sha256

                            else:
                                normalized_backing_file_path = os.path.join(
                                    path_nodes['0']['fs_path'], fs_type, backing_file_path)

                            backing_file['backing_file_path'] = normalized_backing_file_path

                    # Loop over records again, this time to add to the path_nodes dict (used later to construct
                    # the logical path for items in FileSystem. We look at deleted records here; while the value
                    # is empty, the key still exists and has useful info in it.
                    for item in path_items:
                        if not item['key'].startswith(b'CHILD_OF:'):
                            continue

                        # Key format is CHILD_OF:<parent_id>:<name>. The name can itself
                        # contain ':' (e.g. a filename with a colon), so split only on the
                        # first delimiter; partition never raises if ':' is absent.
                        parent, _, name = item['key'][9:].partition(b':')

                        path_node_key = item['value'].decode()
                        if item['value'] == b'':
                            path_node_key = f"deleted-{item['seq']}"

                        path_nodes[path_node_key] = {
                            'name': name.decode(),
                            'type': fs_type,
                            'origin_id': origin_id,
                            'parent': parent.decode(),
                            'fs_path': '',
                            'modification_time': '',
                            'seq': item['seq'],
                            'state': item['state'],
                            'source_path': item['origin_file'],
                            'children': {}
                        }

                        if not item['value'] == b'':
                            file_id = item['value'].decode()
                            backing_file = backing_files.get(file_id)
                            if backing_file is None:
                                # The entry names a file_id with no surviving FileInfo
                                # record (its own record was deleted). The name and
                                # logical path are still recoverable, so keep the node
                                # and record what could not be attached to it.
                                unparsed.record(
                                    f'{origin_domain} ({fs_type}) file_id {file_id}',
                                    'no FileInfo record; path and metadata unavailable')
                            else:
                                path_nodes[path_node_key].update({
                                    'fs_path': backing_file.get('backing_file_path'),
                                    'modification_time': backing_file.get('modification_time'),
                                    'file_exists': backing_file.get('file_exists'),
                                    'file_size': backing_file.get('file_size'),
                                    'magic_results': backing_file.get('magic_results'),
                                    'file_sha256': backing_file.get('file_sha256'),
                                })

                        result_count += 1

                    # Build logical paths for the FileSystem
                    for entry_id, node in path_nodes.items():
                        parent_id = node.get('parent')
                        if not parent_id:
                            node_tree[entry_id] = node
                            continue

                        parent_node = path_nodes.get(parent_id)
                        if parent_node is None:
                            log.debug(f' - Missing parent {parent_id} for node {entry_id}; treating as root')
                            node_tree[entry_id] = node
                            continue

                        parent_node['children'][entry_id] = node

                    if '0' not in node_tree:
                        # Without a root there is no logical path to build, so this
                        # origin's entries never reach the output at all.
                        unparsed.source(f'{origin_domain} ({fs_type})',
                                      'missing root node; logical paths not built')
                        continue

                    self.build_logical_fs_path(node_tree['0'])
                    flattened_list = []
                    self.flatten_nodes_to_list(flattened_list, node_tree['0'])

                    for item in flattened_list:
                        result_list.append(Chrome.FileSystemItem(
                            profile=self.profile_path, origin=item.get('origin'), key=item.get('logical_path'),
                            value=item.get('local_path'), seq=item['seq'], state=item['state'],
                            source_path=str(item['source_path']), last_modified=item.get('modification_time'),
                            file_exists=item.get('file_exists'), file_size=item.get('file_size'),
                            magic_results=item.get('magic_results'), file_sha256=item.get('file_sha256')
                        ))

        self.parsed_storage.extend(result_list)
        return unparsed.result(len(result_list))

    def get_site_characteristics(self, path, dir_name):
        result_list = []
        unparsed = ParseFailures('Site Characteristics')

        self.build_md5_hash_list_of_origins()

        log.info('Site Characteristics:')
        sc_root_path = os.path.join(path, dir_name)
        log.info(f' - Reading from {sc_root_path}')

        # Grab listing of 'Site Characteristics' directory
        if not os.path.isdir(sc_root_path):
            log.error(f' - {sc_root_path} is not a directory')
            return None

        sc_root_listing = os.listdir(sc_root_path)
        log.debug(f' - {len(sc_root_listing)} files in Site Characteristics directory: {str(sc_root_listing)}')

        source_item = utils.relpath(sc_root_path, self.profile_path)

        items = utils.get_ldb_records(sc_root_path, unparsed)
        for item in items:
            try:
                from pyhindsight.lib.proto.components.performance_manager.persistence.site_data.site_data_pb2 import SiteDataProto

                if item['key'] == b'database_metadata':
                    # Bookkeeping, not a SiteDataProto: the value is the store's bare
                    # schema version. Surface it as parser context rather than dropping
                    # it on the floor, then skip the record.
                    #
                    # The version warning used to call .encode() on item['value'], which
                    # is bytes and so has no .encode(). On any store not at the expected
                    # version -- b'2' is in the wild -- that raised AttributeError before
                    # reaching the `continue`, and the record surfaced through the outer
                    # handler as `Exception parsing SiteDataProto`. It fires on healthy
                    # profiles, so it was pure noise, and noise that trains the reader to
                    # skim past errors in the log.
                    schema_version = item['value'].decode('utf-8', errors='replace')
                    if item['value'] == SITE_CHARACTERISTICS_SCHEMA_VERSION:
                        log.info(f' - Site Characteristics schema version {schema_version}')
                    else:
                        # The remaining records are still parsed; only this one is skipped.
                        log.warning(
                            f' - Site Characteristics schema version {schema_version}; this parser '
                            f'was written against version '
                            f'{SITE_CHARACTERISTICS_SCHEMA_VERSION.decode()}. Parsing the records '
                            f'anyway.')
                    continue

                raw_proto = item['value']

                # Deleted records won't have a value
                if raw_proto:
                    # SiteDataProto built from components/performance_manager/persistence/site_data/site_data.proto
                    parsed_proto = SiteDataProto.FromString(raw_proto)
                    last_loaded = parsed_proto.last_loaded
                else:
                    parsed_proto = ''
                    last_loaded = 0

                matched_url = self.origin_hashes.get(item['key'].decode(), f'MD5 of origin: {item["key"].decode()}')

                sc_record = Chrome.SiteSetting(
                    # A deleted record carries no proto and so no last_loaded; none_if_unset
                    # leaves those un-timestamped rather than dating them to the epoch.
                    self.profile_path, url=matched_url,
                    timestamp=utils.to_datetime(last_loaded, self.timezone, none_if_unset=True),
                    key=f'Status: {item["state"]}', value=str(parsed_proto), interpretation='')
                sc_record.row_type += ' (characteristic)'
                sc_record.source_item = source_item
                result_list.append(sc_record)

            except Exception as e:
                log.exception(f' - Exception parsing SiteDataProto ({item}): {e}')

        self.parsed_artifacts.extend(result_list)
        return unparsed.result(len(result_list))

    def get_sync_data(self, path, dir_name):
        result_list = []
        unparsed = ParseFailures('Sync Data')

        log.info('Sync Data:')
        sync_data_root_path = os.path.join(path, dir_name)
        log.info(f' - Reading from {sync_data_root_path}')

        # Grab listing of 'Sync Data' directory
        if not os.path.isdir(sync_data_root_path):
            log.error(f' - {sync_data_root_path} is not a directory')
            return None

        sd_root_listing = os.listdir(sync_data_root_path)
        log.debug(f' - {len(sd_root_listing)} files in Sync Data directory: {str(sd_root_listing)}')

        if 'LevelDB' in sd_root_listing:
            sync_data_root_path = os.path.join(sync_data_root_path, 'LevelDB')

        log.info(f' - Reading from {sync_data_root_path}')

        items = utils.get_ldb_records(sync_data_root_path, unparsed)

        from pyhindsight.lib.proto.components.sync.protocol.device_info_specifics_pb2 import DeviceInfoSpecifics
        from pyhindsight.lib.proto.components.sync.protocol.session_specifics_pb2 import SessionSpecifics
        from pyhindsight.lib.proto.components.sync.protocol.entity_metadata_pb2 import EntityMetadata
        from pyhindsight.lib.proto.components.sync.protocol.data_type_state_pb2 import DataTypeState
        from pyhindsight.lib.proto.components.sync.protocol.data_type_store_schema_descriptor_pb2 import \
            DataTypeStoreSchemaDescriptor
        from pyhindsight.lib.proto.components.sync.protocol.user_event_specifics_pb2 import UserEventSpecifics
        from pyhindsight.lib.proto.components.sync.protocol.user_consent_specifics_pb2 import UserConsentSpecifics
        from pyhindsight.lib.proto.components.sync.protocol.persisted_entity_data_pb2 import PersistedEntityData
        from pyhindsight.lib.proto.components.sync.protocol.account_setting_specifics_pb2 import \
            AccountSettingSpecifics
        from pyhindsight.lib.proto.components.sync.protocol.collaboration_group_specifics_pb2 import \
            CollaborationGroupSpecifics
        from pyhindsight.lib.proto.components.sync.protocol.shared_tab_group_account_data_specifics_pb2 import \
            SharedTabGroupAccountDataSpecifics
        from pyhindsight.lib.proto.components.sync.protocol.webauthn_credential_specifics_pb2 import \
            WebauthnCredentialSpecifics
        from pyhindsight.lib.proto.components.send_tab_to_self.proto.send_tab_to_self_pb2 import SendTabToSelfLocal
        from pyhindsight.lib.proto.components.reading_list.core.proto.reading_list_pb2 import ReadingListLocal
        from pyhindsight.lib.proto.components.sync.protocol.sync_enums_pb2 import SyncEnums

        # Sync Data is Chromium's DataTypeStore. Its keys are "<data type>-dt-<storage key>" for an
        # entity's data, "<data type>-md-<storage key>" for that entity's EntityMetadata, and
        # "<data type>-GlobalMetadata" for the type's DataTypeState, plus one schema descriptor.
        # A data type kept in account storage (separate from the local copy) has "A-" in front.
        sync_key_re = re.compile(rb'^(?:A-)?([a-z0-9_]+)-(dt-|md-|GlobalMetadata$)')

        # The message each data type's sync bridge stores for an entity's data. The bridges for
        # most of the older types are SyncableServices, which all store PersistedEntityData.
        data_classes = {
            'device_info': DeviceInfoSpecifics,
            'sessions': SessionSpecifics,
            'user_events': UserEventSpecifics,
            'user_consent': UserConsentSpecifics,
            'send_tab_to_self': SendTabToSelfLocal,
            'reading_list': ReadingListLocal,
            'account_setting': AccountSettingSpecifics,
            'collaboration_group': CollaborationGroupSpecifics,
            'shared_tab_group_account_data': SharedTabGroupAccountDataSpecifics,
            'webauthn_credential': WebauthnCredentialSpecifics,
        }
        for data_type in ('preferences', 'priority_preferences', 'os_preferences', 'os_priority_preferences',
                          'search_engines', 'apps', 'app_settings', 'app_list', 'extensions', 'extension_settings',
                          'themes', 'dictionary', 'history_delete_directives', 'arc_package',
                          'managed_user_settings'):
            data_classes[data_type] = PersistedEntityData

        # Row types from before the type names came from the keys
        record_type_names = {'search_engines': 'search engine'}

        os_type_labels = {
            'OS_TYPE_UNSPECIFIED': 'Unspecified',
            'OS_TYPE_WINDOWS': 'Windows',
            'OS_TYPE_MAC': 'macOS',
            'OS_TYPE_LINUX': 'Linux',
            'OS_TYPE_CHROME_OS_ASH': 'ChromeOS (Ash)',
            'OS_TYPE_ANDROID': 'Android',
            'OS_TYPE_IOS': 'iOS',
            'OS_TYPE_CHROME_OS_LACROS': 'ChromeOS (Lacros)',
            'OS_TYPE_FUCHSIA': 'Fuchsia',
        }
        for item in items:
            raw_proto = item['value']
            key = bytes(item['key'])
            parsed_proto = None
            proto_class = None
            record_type = "sync data"
            value_str = ""

            key_match = sync_key_re.match(key)
            if key == b'_mts_schema_descriptor':
                record_type = 'schema descriptor'
                proto_class = DataTypeStoreSchemaDescriptor
            elif key_match and key_match.group(2) == b'md-':
                record_type = 'entity metadata'
                proto_class = EntityMetadata
            elif key_match and key_match.group(2) == b'GlobalMetadata':
                record_type = 'global metadata'
                # The progress marker's "token" field (#2) is opaque bytes by design, but is sometimes
                # a nested protobuf; I'm unsure of the matching proto definition. Not parsing it for now.
                proto_class = DataTypeState
            elif key_match:
                data_type = key_match.group(1).decode()
                record_type = record_type_names.get(data_type, data_type.replace('_', ' '))
                proto_class = data_classes.get(data_type)

            # Only live records have a value; deleted records won't
            if raw_proto:
                if proto_class:
                    try:
                        parsed_proto = proto_class.FromString(raw_proto)
                    except Exception as e:
                        log.debug(f" - Sync Data record {key} did not parse as {proto_class.__name__}: {e}")

                # Without a vendored .proto for this record (Edge has data types Chromium doesn't, for
                # example), decode it without a schema; its fields are then shown by number.
                if parsed_proto is None:
                    parsed_proto = utils.schemaless_proto(raw_proto)
                    if parsed_proto is None:
                        log.debug(f" - Sync Data record {key} is not a protobuf (value_len={len(raw_proto)})")

                if isinstance(parsed_proto, DeviceInfoSpecifics):
                    cache_guid = parsed_proto.cache_guid
                    if cache_guid:
                        os_type_value = parsed_proto.os_type
                        model_value = parsed_proto.model
                        try:
                            os_type_value = SyncEnums.OsType.Name(os_type_value)
                        except ValueError:
                            pass
                        if isinstance(os_type_value, str):
                            os_type_value = os_type_labels.get(os_type_value, os_type_value)

                        if cache_guid not in self.originator_guids:
                            self.originator_guids[cache_guid] = {
                                'hostname': parsed_proto.client_name,
                                'os_type': os_type_value,
                                'model': model_value,
                            }

            # If we have a value, but it couldn't be parsed as a protobuf, show the raw value
            if raw_proto and parsed_proto is None:
                value_str = f"Raw value: {item['value'].hex()}"

            if parsed_proto is not None:
                value_str = utils.proto_to_text(parsed_proto)

            key_value = item.get('key')
            if isinstance(key_value, bytes):
                key_value = key_value.decode(errors='replace')

            sync_record = Chrome.SyncDataItem(
                profile=self.profile_path,
                key=key_value,
                value=value_str,
                row_type=record_type,
                interpretation='',
                source_path=str(item.get('origin_file', '')),
                offset=item.get('offset'),
                seq=item.get('seq'),
                state=item.get('state'),
                file_type=item.get('file_type'))
            result_list.append(sync_record)

        self.parsed_sync_data.extend(result_list)
        return unparsed.result(len(result_list))

    # Specifics field names whose data type goes by a different name in Chromium's
    # DataTypeToStableLowerCaseString, which is the name Sync Data keys use.
    sync_type_names = {
        'app': 'apps', 'app_setting': 'app_settings', 'autofill_profile': 'autofill_profiles',
        'bookmark': 'bookmarks', 'cookie': 'cookies', 'extension': 'extensions',
        'extension_setting': 'extension_settings', 'history_delete_directive': 'history_delete_directives',
        'managed_user_setting': 'managed_user_settings', 'os_preference': 'os_preferences',
        'os_priority_preference': 'os_priority_preferences', 'password': 'passwords', 'preference': 'preferences',
        'printer': 'printers', 'printers_authorization_server': 'printers_authorization_servers',
        'priority_preference': 'priority_preferences', 'search_engine': 'search_engines',
        'security_event': 'security_events', 'session': 'sessions', 'theme': 'themes', 'typed_url': 'typed_urls',
        'user_event': 'user_events', 'wallet_metadata': 'autofill_wallet_metadata', 'web_app': 'web_apps',
        'wifi_configuration': 'wifi_configurations',
    }

    @staticmethod
    def sync_entity_state(metadata):
        """A short state for one EntityMetadata, from the fields Chrome keeps for committing it.

        - 'synced': no local change waiting, and the server has a version of it
        - 'pending upload': a local change the server hasn't confirmed yet
          (sequence_number is past acked_sequence_number)
        - 'deleted' / 'deleted, pending upload': the same, for an entity marked deleted
        - 'tracked': sync keeps metadata for it, but its state can't be told, as the metadata
          is encrypted (passwords) or has neither a pending change nor a server version

        Source: components/sync/protocol/entity_metadata.proto.
        """
        if metadata is None:
            return 'tracked'
        pending = metadata.sequence_number > metadata.acked_sequence_number
        if metadata.is_deleted:
            return 'deleted, pending upload' if pending else 'deleted'
        if pending:
            return 'pending upload'
        # server_version is -1 until the server has seen the entity.
        return 'synced' if metadata.server_version >= 0 else 'tracked'

    @staticmethod
    def _url_and_title(url, title):
        """'url "title"', without whichever is missing, or None if both are."""
        return ' '.join(([f'{url}'] if url else []) + ([f'"{title}"'] if title else [])) or None

    @staticmethod
    def _bookmark_descriptions(roots, unparsed):
        """{node id: description} for every node in a Bookmarks file's roots, folders included.

        A roots or children of the wrong JSON type is recorded in unparsed (a ParseFailures)
        and costs only the nodes in it.
        """
        descriptions = {}

        def walk(node, parent_name):
            if not isinstance(node, dict):
                return
            name = node.get('name')
            if node.get('type') == 'url':
                named = Chrome._url_and_title(node.get('url'), name)
                description = f'Bookmark {named}' if named else 'Bookmark, no URL or name'
            else:
                description = f'Bookmark folder "{name}"' if name else 'Bookmark folder, no name'
                if parent_name:
                    description += f' in "{parent_name}"'
            if node.get('id') is not None:
                descriptions[str(node['id'])] = description
            children = node.get('children')
            if isinstance(children, list):
                for child in children:
                    walk(child, name)
            elif children is not None:
                unparsed.record(f'bookmark node {node.get("id")}', 'children is not a list')

        if isinstance(roots, dict):
            for root in roots.values():
                walk(root, None)
        elif roots is not None:
            unparsed.record('bookmark roots', 'not an object')
        return descriptions

    def get_sync_metadata(self, path, file_name):
        """Read the sync metadata a data type keeps in its own file instead of Sync Data.

        Autofill and payments (Web Data), passwords (Login Data), history (History) and
        bookmarks (Bookmarks) don't use the Sync Data LevelDB. Each keeps the same two things
        in its own file: an EntityMetadata for every synced entity and a DataTypeState for the
        data type. Their rows get keys in the Sync Data format ("<data type>-md-<storage key>"
        and "<data type>-GlobalMetadata", with "A-" in front for account storage), so both
        sources filter the same way; the source path says which file a row came from.
        """
        read = self._read_sync_metadata(path, file_name)
        if read is None:
            return None
        results, unparsed = read
        self.parsed_sync_data.extend(results)
        return unparsed.result(len(results))

    def _read_sync_metadata(self, path, file_name):
        """(rows, ParseFailures) for the sync metadata in one file, or None if it can't be opened.

        Each entity's row has its sync_state and, where the storage key names a record in the
        same file, refers_to: a login (never its password), a URL, a visit or a bookmark. A
        deleted entity isn't given one, as its id may have been used again since.
        """
        from pyhindsight.lib.proto.components.sync.protocol.entity_metadata_pb2 import EntityMetadata
        from pyhindsight.lib.proto.components.sync.protocol.data_type_state_pb2 import DataTypeState
        from pyhindsight.lib.proto.components.sync.protocol.bookmark_model_metadata_pb2 import \
            BookmarkModelMetadata
        from pyhindsight.lib.proto.components.sync.protocol.entity_specifics_pb2 import EntitySpecifics
        from pyhindsight.lib.proto.components.autofill.core.browser.proto.autofill_sync_pb2 import \
            AutofillSyncStorageKey

        results = []
        unparsed = ParseFailures(f'Sync metadata ({file_name})')
        source_path = os.path.join(path, file_name)
        log.info(f'Sync metadata from {file_name}:')

        prefix = 'A-' if file_name in ('Account Web Data', 'Login Data For Account', 'AccountBookmarks') else ''
        specifics_names = {field.number: field.name for field in EntitySpecifics.DESCRIPTOR.fields}

        def as_bytes(value):
            # utils.text_factory hands back a TEXT column as str when it happens to be valid UTF-8
            return value.encode('utf-8') if isinstance(value, str) else value

        def decode(proto_class, value, key):
            """Return (message, text) for one stored blob; message is None if it isn't a proto_class."""
            value = as_bytes(value)
            if value is None or value == b'':
                return None, ''
            if not isinstance(value, bytes):
                # SQLite can hold a number in a BLOB column; only a damaged database has one.
                unparsed.record(key, f'not a {proto_class.__name__}')
                return None, f'Raw value: {value}'
            try:
                message = proto_class.FromString(value)
                return message, utils.proto_to_text(message)
            except Exception as e:
                log.debug(f' - {key} in {file_name} did not parse as {proto_class.__name__}: {e}')
            message = utils.schemaless_proto(value)
            if message is not None:
                return None, utils.proto_to_text(message)
            unparsed.record(key, f'not a {proto_class.__name__}')
            return None, f'Raw value: {value.hex()}'

        def type_name(state, default):
            """Name a data type from the specifics field number its DataTypeState records."""
            if state is not None and state.progress_marker.data_type_id:
                name = specifics_names.get(state.progress_marker.data_type_id)
                if name:
                    return Chrome.sync_type_names.get(name, name)
            return default

        def storage_key_text(storage_key, data_type):
            if isinstance(storage_key, (int, float)):
                return str(storage_key)
            storage_key = as_bytes(storage_key)
            # An autocomplete entry's storage key is the entry itself: its field name and value
            if data_type == 'autofill':
                try:
                    autofill_key = AutofillSyncStorageKey.FromString(storage_key)
                    if autofill_key.HasField('name') and autofill_key.SerializeToString() == storage_key:
                        return ' '.join(utils.proto_to_text(autofill_key).splitlines())
                except Exception:
                    pass
            if utils.is_printable_text(storage_key):
                return storage_key.decode('utf-8')
            message = utils.schemaless_proto(storage_key)
            if message is not None:
                return ' '.join(line.strip() for line in utils.proto_to_text(message).splitlines())
            return storage_key.hex()

        def entity_key(data_type, storage_key, table, row_number):
            """The row's key, or None (recorded as unparsed) if it has no storage key.

            Chromium declares storage_key NOT NULL, so only a damaged database has one missing.
            That row is skipped rather than given an invented key, and the rest of the file is kept.
            """
            if storage_key is None:
                unparsed.record(f'{table} row {row_number}', 'no storage_key')
                return None
            return f'{data_type}-md-{storage_key_text(storage_key, data_type)}'

        def add(key, value, row_type, metadata=None, refers_to=None, encrypted=False):
            # Read from the live table or file, so these are live records; only the Sync Data
            # LevelDB can hold deleted ones.
            sync_state = None
            if row_type == 'entity metadata':
                sync_state = Chrome.sync_entity_state(None if encrypted else metadata)
                if metadata is not None and metadata.is_deleted:
                    refers_to = None
            results.append(Chrome.SyncDataItem(
                profile=self.profile_path, key=prefix + key, value=value, row_type=row_type,
                interpretation='', source_path=source_path, state='Live',
                sync_state=sync_state, refers_to=refers_to))

        if file_name in ('Bookmarks', 'AccountBookmarks'):
            outside = utils.outside_link(os.path.join(path, file_name), self.evidence_roots)
            if outside:
                utils.note_open_failure(self, path, file_name, utils.describe_outside_link(*outside))
                return None
            try:
                with open(source_path, encoding='utf-8', errors='replace') as f:
                    bookmarks = json.load(f)
                encoded = bookmarks.get('sync_metadata')
            except Exception as e:
                unparsed.source(source_path, f'could not be read as JSON ({e})')
                return results, unparsed
            if not encoded:
                return results, unparsed
            try:
                metadata = BookmarkModelMetadata.FromString(base64.b64decode(encoded))
            except Exception as e:
                unparsed.source(source_path, f'sync_metadata is not a BookmarkModelMetadata ({e})')
                return results, unparsed

            # Each entity's storage key is the id of its bookmark node in the same file
            nodes = self._bookmark_descriptions(bookmarks.get('roots'), unparsed)
            add('bookmarks-GlobalMetadata', utils.proto_to_text(metadata.data_type_state), 'global metadata')
            for bookmark in metadata.bookmarks_metadata:
                add(f'bookmarks-md-{bookmark.id}', utils.proto_to_text(bookmark.metadata), 'entity metadata',
                    metadata=bookmark.metadata, refers_to=nodes.get(str(bookmark.id)))
            return results, unparsed

        conn = utils.open_sqlite_db(self, path, file_name)
        if not conn:
            return None

        try:
            tables = {row['name'] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}

            def columns(table):
                return {row['name'] for row in conn.execute(f'PRAGMA table_info({table})')}

            # Web Data's tables hold several data types, told apart by a model_type number (absent
            # before Chrome 69, when autocomplete was the only one). That number is internal, so each
            # type is named from its DataTypeState instead.
            for state_table, entity_table, default_type in (
                    ('autofill_model_type_state', 'autofill_sync_metadata', 'autofill'),
                    ('plus_address_sync_model_type_state', 'plus_address_sync_entity_metadata', None)):
                type_names = {}
                if state_table in tables:
                    type_column = 'model_type' if 'model_type' in columns(state_table) else None
                    for row in conn.execute(f'SELECT * FROM {state_table}'):
                        model_type = row.get(type_column) if type_column else None
                        state, text = decode(DataTypeState, row.get('value'), f'{state_table} {model_type}')
                        fallback = default_type if type_column is None else f'model_type_{model_type}'
                        type_names[model_type] = type_name(state, fallback)
                        add(f'{type_names[model_type]}-GlobalMetadata', text, 'global metadata')
                if entity_table in tables:
                    type_column = 'model_type' if 'model_type' in columns(entity_table) else None
                    for row_number, row in enumerate(conn.execute(f'SELECT * FROM {entity_table}'), 1):
                        model_type = row.get(type_column) if type_column else None
                        data_type = type_names.get(model_type) or (
                            default_type if type_column is None else f'model_type_{model_type}')
                        key = entity_key(data_type, row.get('storage_key'), entity_table, row_number)
                        if key is None:
                            continue
                        # An autocomplete entry's key already holds its field name and value.
                        message, text = decode(EntityMetadata, row.get('value'), key)
                        add(key, text, 'entity metadata', metadata=message)

            # The records the storage keys name, looked up in this file. Each lookup is None
            # when the table or column isn't there.
            def lookup(table, needed, sql):
                if table not in tables or not needed <= columns(table):
                    return None
                return lambda storage_key: conn.execute(sql, (storage_key,)).fetchall()

            # Login Data: logins.id, added in Chrome 73. Named by URL and username, never the password.
            find_login = lookup(
                'logins', {'id', 'origin_url', 'username_value', 'blacklisted_by_user'},
                'SELECT origin_url, username_value, blacklisted_by_user FROM logins WHERE id = ?')

            def login_text(storage_key):
                rows = find_login(storage_key) if find_login else []
                if not rows:
                    return None
                row = rows[0]
                site = f' for {row.get("origin_url")}' if row.get('origin_url') else ''
                if row.get('blacklisted_by_user'):
                    return f'"Never save password" entry{site}'
                if row.get('username_value'):
                    return f'Login{site}, username "{row.get("username_value")}"'
                return f'Login{site}, no username'

            # History: urls.id for typed_urls, and the visit's time for history. Several visits
            # can share one time (a redirect chain), so each is named.
            find_url = lookup('urls', {'id', 'url', 'title'}, 'SELECT url, title FROM urls WHERE id = ?')
            find_visits = lookup('visits', {'url', 'visit_time'},
                                 'SELECT u.url, u.title FROM visits v JOIN urls u ON u.id = v.url '
                                 'WHERE v.visit_time = ? ORDER BY v.id') if find_url else None

            def history_text(data_type, storage_key):
                if data_type == 'typed_urls':
                    rows, label = (find_url(storage_key) if find_url else []), 'URL'
                else:
                    rows, label = (find_visits(storage_key) if find_visits else []), 'Visit to'
                named = (Chrome._url_and_title(row.get('url'), row.get('title')) for row in rows)
                return '; '.join(f'{label} {name}' for name in named if name) or None

            # Login Data: passwords. Chrome encrypts each entity's metadata as it does the passwords.
            if 'sync_model_metadata' in tables:
                for row in conn.execute('SELECT model_metadata FROM sync_model_metadata'):
                    state, text = decode(DataTypeState, row.get('model_metadata'), 'sync_model_metadata')
                    add(f"{type_name(state, 'passwords')}-GlobalMetadata", text, 'global metadata')
            if 'sync_entities_metadata' in tables:
                for row_number, row in enumerate(
                        conn.execute('SELECT storage_key, metadata FROM sync_entities_metadata'), 1):
                    key = entity_key('passwords', row.get('storage_key'), 'sync_entities_metadata', row_number)
                    if key is None:
                        continue
                    refers_to = login_text(row.get('storage_key'))
                    metadata = as_bytes(row.get('metadata'))
                    # v20 is app-bound encryption (Chrome 127+), which decrypt_cookie can't undo
                    if isinstance(metadata, bytes) and metadata[:3] in (b'v10', b'v11', b'v20'):
                        decrypted = self.decrypt_cookie(metadata)
                        if not isinstance(decrypted, bytes):
                            add(key, '<encrypted>', 'entity metadata', refers_to=refers_to, encrypted=True)
                            continue
                        metadata = decrypted
                    message, text = decode(EntityMetadata, metadata, key)
                    add(key, text, 'entity metadata', metadata=message, refers_to=refers_to)

            # History: typed URLs in older versions, full history in newer ones
            for entity_table, data_type in (('typed_url_sync_metadata', 'typed_urls'),
                                            ('history_sync_metadata', 'history')):
                if entity_table in tables:
                    for row_number, row in enumerate(conn.execute(f'SELECT storage_key, value FROM {entity_table}'), 1):
                        key = entity_key(data_type, row.get('storage_key'), entity_table, row_number)
                        if key is None:
                            continue
                        message, text = decode(EntityMetadata, row.get('value'), key)
                        add(key, text, 'entity metadata', metadata=message,
                            refers_to=history_text(data_type, row.get('storage_key')))
            if 'meta' in tables:
                for meta_key, data_type in (('typed_url_model_type_state', 'typed_urls'),
                                            ('history_model_type_state', 'history')):
                    for row in conn.execute('SELECT value FROM meta WHERE key = ?', (meta_key,)):
                        state, text = decode(DataTypeState, row.get('value'), f'meta {meta_key}')
                        add(f'{type_name(state, data_type)}-GlobalMetadata', text, 'global metadata')

        except sqlite3.Error as e:
            unparsed.source(source_path, f'error reading sync metadata ({e})')
        finally:
            conn.close()

        return results, unparsed

    # The files whose records (logins, visits, bookmarks) have their sync metadata beside them.
    SYNC_RECORD_FILES = ('Login Data', 'Login Data For Account', 'History', 'Bookmarks')

    def apply_sync_states(self):
        """Set sync_state on the logins, bookmarks and visits that have sync metadata.

        Each of those data types keeps its metadata in the file its records come from, keyed
        by the record's own id (a visit's by its time), so this needs nothing but that file.
        The file is read again for it, so a record gets its state whether or not Sync Data
        was parsed (--only logins, for example).
        """
        states = {}
        incomplete = set()  # files whose metadata was only partly read

        def state(source_item, key):
            file_name = os.path.basename(source_item or '')
            if file_name not in self.SYNC_RECORD_FILES:
                return None
            if file_name not in states:
                states[file_name] = {}
                if os.path.exists(os.path.join(self.profile_path, file_name)):
                    try:
                        read = self._read_sync_metadata(self.profile_path, file_name)
                    except Exception as e:
                        # Costs this file's records their state, not those of the other files.
                        log.exception(f' - Could not read the sync state of the records in {file_name}: '
                                      f'{utils.describe_exception(e)}')
                        incomplete.add(file_name)
                        read = None
                    if read and read[1].sources:
                        incomplete.add(file_name)
                        log.warning(f' - Not all sync metadata in {file_name} could be read, so some of its '
                                    f'records may be left without a sync state')
                    for row in (read[0] if read else []):
                        if row.row_type == 'entity metadata':
                            states[file_name][row.key] = row.sync_state
            prefix = 'A-' if file_name == 'Login Data For Account' else ''
            return states[file_name].get(f'{prefix}{key}')

        def as_integer(value):
            """A stored number as the integer Chrome's keys use, however SQLite holds it."""
            try:
                number = int(value)
            except (TypeError, ValueError, OverflowError):
                return value
            return value if isinstance(value, float) and value != number else number

        for item in self.parsed_artifacts:
            if isinstance(item, WebBrowser.LoginItem) and item.login_id is not None:
                item.sync_state = state(item.source_item, f'passwords-md-{item.login_id}')
            elif isinstance(item, (WebBrowser.BookmarkItem, WebBrowser.BookmarkFolderItem)) \
                    and item.bookmark_id is not None:
                item.sync_state = state(item.source_item, f'bookmarks-md-{item.bookmark_id}')
            elif isinstance(item, WebBrowser.URLItem):
                # A visit's own metadata if it has one, or failing that its URL's typed_urls one.
                # Not if the read stopped early, as the visit may have one that wasn't reached.
                found = None
                stored_time = getattr(item, '_stored_visit_time', None)
                if stored_time is not None:
                    found = state(item.source_item, f'history-md-{as_integer(stored_time)}')
                if found is None and item.url_id is not None:
                    url_state = state(item.source_item, f'typed_urls-md-{item.url_id}')
                    # Checked after state(), which is what reads the file.
                    if os.path.basename(item.source_item or '') not in incomplete:
                        found = url_state
                item.sync_state = found

    def get_sync_metadata_files(self, path, file_names):
        """Read the sync metadata in each of file_names, reported as one artifact.

        Most profiles don't sync, so a line per file was mostly zeros; the Source Item column
        already says which file each row came from. A file that can't be read counts as an
        unparsed source, named in the log, and the rest are still read. Returns None only when
        none of them could be read, so that still shows as a failure rather than a count.
        """
        unreadable = ParseFailures('Sync metadata')
        unread = []  # (name, reason) for files that were opened but held nothing readable
        count = sources = records = 0
        read_any = False
        for file_name in file_names:
            self.last_open_failure = None
            try:
                with ParseFailures.collect() as reported:
                    returned = self.get_sync_metadata(path, file_name)
            except Exception as e:
                log.exception(f' - Sync metadata from {file_name}: the parser raised an error')
                unreadable.source(os.path.join(path, file_name), f'parser error ({utils.describe_exception(e)})')
                continue
            if returned is None:
                reason = self.last_open_failure[1] if self.last_open_failure else 'could not be read'
                unreadable.source(os.path.join(path, file_name), reason)
                continue
            if isinstance(returned, ParseResult):
                count += returned.count
                sources += returned.unparsed_sources
                records += returned.unparsed_records
                # Nothing read and the file itself unparsed (bad JSON, or a database that opened
                # and then errored) is a file that couldn't be read, not one with no metadata.
                if returned.count or not returned.unparsed_sources:
                    read_any = True
                else:
                    unread.extend(reported)
            else:
                count += returned
                read_any = True
        if not read_any:
            if unreadable.sources or unread:
                # The reason for every file, not only the last one tried.
                (first, reason), *others = unreadable.sources + unread
                self.last_open_failure = (
                    utils.short_path(first),
                    '; '.join([reason] + [f'{utils.short_path(name)}: {why}' for name, why in others]))
            return None
        return ParseResult(count, sources + len(unreadable.sources), records)

    def build_hsts_domain_hashes(self):
        domains = self.get_clean_hostnames()

        for domain in domains:

            # From https://source.chromium.org/chromium/chromium/src/+
            #  /main:net/http/transport_security_state.cc;l=223:
            #   Converts |hostname| from dotted form ("www.google.com") to the form
            #   used in DNS: "\x03www\x06google\x03com", lowercases that, and returns
            #   the result.
            domain_parts = domain.lower().split('.')
            while len(domain_parts) > 1:
                dns_hostname = ''
                for domain_part in domain_parts:
                    dns_hostname += f'{chr(len(domain_part))}{domain_part}'
                dns_hostname += chr(0)

                # From https://source.chromium.org/chromium/chromium/src/+
                #  /main:net/http/transport_security_persister.h;l=103:
                #    The JSON dictionary keys are strings containing
                #    Base64(SHA256(TransportSecurityState::CanonicalizeHost(domain))).
                hashed_domain = base64.b64encode(
                    hashlib.sha256(dns_hostname.encode()).digest()).decode('utf-8')

                # Check if this is new hash (break if not), add it to the dict,
                # and then repeat with the leading domain part removed.
                if hashed_domain in self.hsts_hashes:
                    break
                self.hsts_hashes[hashed_domain] = '.'.join(domain_parts)
                domain_parts = domain_parts[1:]

    def _list_network(self, network_path):
        """(names in Network, those of Cookies and TransportSecurity that can't be read).

        When Network itself can't be read (a link out of the evidence or to a folder that
        wasn't copied with it, or one that can't be listed), both are named as if they were
        there, so that each is reported. self.network_unlisted says whether it couldn't be
        listed.
        """
        files = {'Cookies': utils.SQLITE_SIDECAR_SUFFIXES, 'TransportSecurity': ('',)}
        self.network_unlisted = False
        if not os.path.isdir(network_path) or utils.outside_link(network_path, self.evidence_roots):
            return list(files), set(files)
        try:
            listing = os.listdir(network_path)
        except OSError as e:
            log.warning(f' - {network_path} could not be listed ({e})')
            self.network_unlisted = True
            return list(files), set(files)

        return listing, {name for name, suffixes in files.items()
                         if name in listing and not self._readable(os.path.join(network_path, name), suffixes)}

    def _readable(self, path, suffixes):
        """Whether the file at `path`, and each of its sidecars there is, can be read."""
        for suffix in suffixes:
            file_path = path + suffix
            if utils.outside_link(file_path, self.evidence_roots):
                return False
            if suffix and not os.path.lexists(file_path):
                continue
            # Only a regular file is opened: opening a named pipe would wait for a writer.
            if not os.path.isfile(file_path):
                return False
            try:
                with open(file_path, 'rb'):
                    pass
            except OSError:
                return False
        return True

    def get_transport_security(self, path, dir_name):
        result_list = []

        # Use the URLs from other previously processed artifacts to generate hashes of domains
        # in the form Chrome uses as the 'host' identifier.
        self.build_hsts_domain_hashes()

        log.info('Transport Security (HSTS):')
        ts_file_path = os.path.join(path, dir_name)
        log.info(f' - Reading from {ts_file_path}')

        # From https://source.chromium.org/chromium/chromium/src/+
        #  /main:net/http/transport_security_persister.h;l=103:
        #    The JSON dictionary keys are strings containing
        #    Base64(SHA256(TransportSecurityState::CanonicalizeHost(domain))).
        #    The reason for hashing them is so that the stored state does not
        #    trivially reveal a user's browsing history to an attacker reading the
        #    serialized state on disk.

        source_item = utils.relpath(ts_file_path, self.profile_path)

        # Opening a named pipe would wait for a writer, and a device could be read forever.
        if os.path.exists(ts_file_path) and not os.path.isfile(ts_file_path):
            log.warning(f' - {ts_file_path} is not a regular file, so it was not read')
            utils.note_open_failure(self, path, dir_name, 'not a regular file, so it was not read')
            return None

        with open(ts_file_path, encoding='utf-8', errors='replace') as f:
            ts_json = json.loads(f.read())

            # There are two versions of the TransportSecurity JSON file. Version 1 has no
            # "version" key and has the HSTS domain hashes as top-level keys. Version 2
            # (Chrome 85, 2020) has "version": 2 and the entries in an "sts" list; it is
            # still current. Chrome stopped reading version 1 in 2021, and its
            # TransportSecurityPersister::Deserialize loads nothing unless "version" is
            # exactly 2.
            version = ts_json.get('version')
            if version not in (None, 2):
                # A version this reader does not know: the entry format is unknown, so
                # read none of them instead of half-reading a future format, as Chrome
                # does. Returning None (not 0) keeps "could not read this file" apart
                # from "read it and it held nothing", the same as the
                # undetermined-version branch below. Recording the reason puts it on the
                # artifact's summary line, not only in this warning. Validating profile
                # bytes with assert also made -O change the behaviour.
                log.warning(f'Transport Security file has unsupported version {version!r}; '
                            'HSTS entries were not read')
                utils.note_open_failure(self, path, dir_name, f'unsupported version {version!r}')
                return None
            elif version == 2:
                hsts = ts_json['sts']

                for item in hsts:
                    if item['host'] in self.hsts_hashes:
                        hsts_domain = self.hsts_hashes[item['host']]
                    else:
                        hsts_domain = f'Encoded domain: {item["host"]}'

                    hsts_record = Chrome.SiteSetting(
                        self.profile_path, url=hsts_domain,
                        timestamp=utils.to_datetime(item['sts_observed'], self.timezone),
                        key='HSTS observed', value=str(item), interpretation='')
                    hsts_record.row_type += ' (hsts)'
                    hsts_record.source_item = source_item
                    result_list.append(hsts_record)

            # Version 1
            elif len(ts_json):
                for hashed_domain, domain_settings in ts_json.items():
                    if hashed_domain in self.hsts_hashes:
                        hsts_domain = self.hsts_hashes[hashed_domain]
                    else:
                        hsts_domain = f'{hashed_domain} (encoded domain)'

                    if domain_settings.get('sts_observed'):
                        hsts_record = Chrome.SiteSetting(
                            self.profile_path, url=hsts_domain,
                            timestamp=utils.to_datetime(domain_settings['sts_observed'], self.timezone),
                            key='HSTS observed', value=f'{hashed_domain}: {domain_settings}', interpretation='')
                        hsts_record.row_type += ' (hsts)'
                        hsts_record.source_item = source_item
                        result_list.append(hsts_record)

            else:
                log.warning('Unable to process TransportSecurity file; could not determine version.')
                return None

        self.parsed_artifacts.extend(result_list)
        return len(result_list)

    # The Topics API stores hosts and domains as hashes. From
    # https://chromium.googlesource.com/chromium/src/+/refs/tags/130.0.6723.0/components/browsing_topics/util.cc:
    #   HashMainFrameHostForStorage: SHA-256 of kMainFrameHostStoragePrefix + host, no key.
    #   HashContextDomainForStorage: HMAC-SHA256 of kContextDomainStoragePrefix + domain,
    #     keyed with the profile's own key (hex_encoded_hmac_key in BrowsingTopicsState).
    # Either way the first 8 bytes of the digest are copied into an int64 in the machine's
    # byte order, which is little-endian on every platform Chrome runs on.
    TOPICS_MAIN_FRAME_HOST_PREFIX = 'TopicsV1_MainFrameHostStorage|'
    TOPICS_CONTEXT_DOMAIN_PREFIX = 'TopicsV1_ContextDomainStorage|'

    @staticmethod
    def topics_digest_to_int(digest):
        return int.from_bytes(digest[:8], 'little', signed=True)

    @classmethod
    def topics_main_frame_host_hash(cls, host):
        return cls.topics_digest_to_int(
            hashlib.sha256((cls.TOPICS_MAIN_FRAME_HOST_PREFIX + host).encode('utf-8')).digest())

    @classmethod
    def topics_context_domain_hash(cls, hmac_key, domain):
        return cls.topics_digest_to_int(
            hmac.new(hmac_key, (cls.TOPICS_CONTEXT_DOMAIN_PREFIX + domain).encode('utf-8'),
                     hashlib.sha256).digest())

    def build_topics_host_hashes(self):
        """Map Topics main frame host hashes back to hosts seen elsewhere in this profile.

        The main frame host is hashed with no secret, so hashing every host Hindsight has
        already parsed and looking for the stored value recovers it, the same way
        build_hsts_domain_hashes recovers HSTS hosts.
        """
        return {self.topics_main_frame_host_hash(host): host for host in self.get_clean_hostnames()}

    def build_topics_context_domain_hashes(self, hmac_key):
        """Map Topics context domain hashes to domains, using the profile's own HMAC key.

        Only needed when BrowsingTopicsSiteData's own hash-to-domain table lacks a row.
        Context domains are registrable domains (facebook.com), so each host is tried along
        with every parent domain of it.
        """
        hashes = {}
        for host in self.get_clean_hostnames():
            parts = host.split('.')
            for i in range(len(parts) - 1):
                domain = '.'.join(parts[i:])
                hashed = self.topics_context_domain_hash(hmac_key, domain)
                if hashed in hashes:
                    break
                hashes[hashed] = domain
        return hashes

    def read_browsing_topics_state(self, path):
        """Return BrowsingTopicsState as a dict, or raise OSError / ValueError."""
        outside = utils.outside_link(os.path.join(path, 'BrowsingTopicsState'), self.evidence_roots)
        if outside:
            raise OSError(utils.describe_outside_link(*outside))
        with open(os.path.join(path, 'BrowsingTopicsState'), encoding='utf-8') as f:
            state = json.load(f)
        if not isinstance(state, dict):
            raise ValueError('top level is not an object')
        return state

    @staticmethod
    def topics_hmac_key(state):
        try:
            return bytes.fromhex(state.get('hex_encoded_hmac_key') or '') or None
        except (TypeError, ValueError):
            return None

    def topics_time(self, value):
        """A time the Topics API stored, or None if it's 0 (none was recorded) or unreadable."""
        try:
            return utils.to_datetime(
                int(value), self.timezone, unit='webkit_us', none_if_unset=True, none_on_failure=True)
        except (TypeError, ValueError, OverflowError):  # OverflowError is int() of infinity
            return None

    @staticmethod
    def query_topics_context_domains(conn):
        """BrowsingTopicsSiteData's hash-to-domain table, or None if it can't be read. Chrome
        added it later without changing the database's version, so an older one has none."""
        try:
            return {row['hashed_context_domain']: row['context_domain'] for row in conn.execute(
                'SELECT hashed_context_domain, context_domain '
                'FROM browsing_topics_api_hashed_to_unhashed_domain')}
        except sqlite3.Error as e:
            log.warning(f' - Could not read Topics context domains: {e}')
            return None

    def read_topics_context_domains(self, path):
        """Return BrowsingTopicsSiteData's hash-to-domain table, or None if it can't be read."""
        if not os.path.exists(os.path.join(path, 'BrowsingTopicsSiteData')):
            return None
        conn = utils.open_sqlite_db(self, path, 'BrowsingTopicsSiteData')
        if not conn:
            return None
        try:
            return self.query_topics_context_domains(conn)
        finally:
            conn.close()

    def get_browsing_topics(self, path, database):
        """Topics API calls from BrowsingTopicsSiteData, one row per caller and page host.

        Chromium keeps one row per (context domain, main frame host) pair and overwrites
        last_usage_time on each call, so a row is the most recent time that caller used the
        Topics API on a page from that host. The host is stored only as a hash, recovered by
        build_topics_host_hashes.
        """
        result_list = []
        log.info('Browsing Topics:')
        source_item = utils.relpath(os.path.join(path, database), self.profile_path)

        conn = utils.open_sqlite_db(self, path, database)
        if not conn:
            return None
        try:
            usages = conn.execute(
                'SELECT hashed_context_domain, hashed_main_frame_host, last_usage_time '
                'FROM browsing_topics_api_usages').fetchall()
            context_domains = self.query_topics_context_domains(conn) or {}
        except sqlite3.Error as e:
            log.error(f' - Could not read {database}: {e}')
            utils.note_open_failure(self, path, database, f'could not be queried ({e})')
            return None
        finally:
            conn.close()

        host_hashes = self.build_topics_host_hashes() if usages else {}

        # Fall back to the profile's HMAC key only if the database's own table is missing a
        # caller, which it should not be; this keeps the key out of the common path.
        fallback_domains = {}
        if any(row['hashed_context_domain'] not in context_domains for row in usages):
            try:
                hmac_key = self.topics_hmac_key(self.read_browsing_topics_state(path))
            except (OSError, ValueError):
                hmac_key = None
            if hmac_key:
                fallback_domains = self.build_topics_context_domain_hashes(hmac_key)

        for row in usages:
            hashed_host = row['hashed_main_frame_host']
            hashed_domain = row['hashed_context_domain']
            context_domain = context_domains.get(hashed_domain) or fallback_domains.get(hashed_domain)

            url = host_hashes.get(hashed_host, f'Hashed main frame host: {hashed_host}')
            interpretation = ''
            if (hashed_host not in host_hashes or not context_domain) and self.artifact_filter.skipped_artifacts:
                interpretation = 'Hashed names are identified from the other artifacts that were parsed. ' \
                                 'This run parsed only some, so parsing them all may identify more.'
            if context_domain:
                value = f'Called by {context_domain}; main frame host hash {hashed_host}'
            else:
                value = f'Called by unresolved context domain (hash {hashed_domain}); ' \
                        f'main frame host hash {hashed_host}'

            usage = Chrome.SiteSetting(
                self.profile_path, url=url,
                timestamp=self.topics_time(row['last_usage_time']),
                key='Topics API call', value=value, interpretation=interpretation)
            usage.row_type += ' (browsing topics)'
            usage.source_item = source_item
            result_list.append(usage)

        self.parsed_artifacts.extend(result_list)
        return len(result_list)

    def get_browsing_topics_epochs(self, path, file_name):
        """The topics Chrome calculated for this profile, from BrowsingTopicsState.

        One row per topic per epoch (one epoch per weekly calculation), at the epoch's
        calculation time. Topics at or after padded_top_topics_start_index were chosen at
        random to pad the list, not calculated from browsing
        (components/browsing_topics/epoch_topics.h); the row says which. An epoch with no
        topics (a failed calculation, too little history, or history deleted) gets one row
        so its absence is visible.
        """
        from pyhindsight.browsers.browsing_topics_taxonomy import TOPIC_NAMES

        result_list = []
        unparsed = ParseFailures('Browsing Topics Epochs')
        log.info('Browsing Topics Epochs:')
        source_item = utils.relpath(os.path.join(path, file_name), self.profile_path)

        try:
            state = self.read_browsing_topics_state(path)
        except (OSError, ValueError) as e:
            log.error(f' - Could not read {file_name}: {e}')
            utils.note_open_failure(self, path, file_name, str(e))
            return None

        context_domains = self.read_topics_context_domains(path) or {}
        hmac_key = self.topics_hmac_key(state)
        fallback_domains = None

        def domain_name(hashed):
            nonlocal fallback_domains
            if hashed in context_domains:
                return context_domains[hashed]
            if hmac_key:
                if fallback_domains is None:
                    fallback_domains = self.build_topics_context_domain_hashes(hmac_key)
                if hashed in fallback_domains:
                    return fallback_domains[hashed]
            return f'hash {hashed}'

        epochs = state.get('epochs') or []
        for epoch_index, epoch in enumerate(epochs):
            if not isinstance(epoch, dict):
                unparsed.record(f'epochs[{epoch_index}]', 'not an object')
                continue

            # Chrome writes 0 for a calculation that failed.
            calculation_time = self.topics_time(epoch.get('calculation_time'))

            versions = f'taxonomy v{epoch.get("taxonomy_version")}, model v{epoch.get("model_version")}'
            topics = epoch.get('top_topics_and_observing_domains') or []

            if not topics:
                empty = Chrome.SiteSetting(
                    self.profile_path, url='', timestamp=calculation_time,
                    key='No topics calculated', value=versions, interpretation='')
                empty.row_type += ' (browsing topics epoch)'
                empty.source_item = source_item
                result_list.append(empty)
                continue

            padded_start = epoch.get('padded_top_topics_start_index')
            if not isinstance(padded_start, int):
                padded_start = len(topics)

            for topic_index, entry in enumerate(topics):
                try:
                    topic_id = int(entry['topic'])
                    hashed_domains = [int(h) for h in entry.get('hashed_domains') or []]
                except (KeyError, TypeError, ValueError) as e:
                    unparsed.record(f'epochs[{epoch_index}] topic {topic_index}', f'could not be read ({e})')
                    continue

                topic_name = TOPIC_NAMES.get(topic_id)
                key = f'Topic {topic_id}: {topic_name}' if topic_name else f'Topic {topic_id}'

                if topic_index >= padded_start:
                    value = f'Random padding, not calculated from browsing; {versions}'
                else:
                    observers = ', '.join(domain_name(h) for h in hashed_domains) or 'none recorded'
                    value = f'Calculated from browsing; observed by: {observers}; {versions}'

                topic_row = Chrome.SiteSetting(
                    self.profile_path, url='', timestamp=calculation_time,
                    key=key, value=value, interpretation='')
                topic_row.row_type += ' (browsing topics epoch)'
                topic_row.source_item = source_item
                result_list.append(topic_row)

        self.parsed_artifacts.extend(result_list)
        return unparsed.result(len(result_list))

    # Seconds to wait before each retry of a KG API batch that hit a passing network error.
    KG_RETRY_DELAYS = (1, 3)
    # Batches that fail every attempt, one after another, before the rest are not sent.
    KG_MAX_FAILED_IN_A_ROW = 2

    def resolve_kg_entities(self, api_key):
        """Resolve Knowledge Graph entity/category IDs to human-readable names via Google's KG API."""
        if not self.kg_entities or not api_key:
            if self.kg_entities and not api_key:
                log.warning('Knowledge Graph entity IDs found but no API key configured; '
                            'skipping resolution. Add "kg_api_key" to hindsight_config.json to enable.')
            return

        import http.client
        import urllib.request
        import urllib.parse
        import urllib.error

        unresolved_ids = [kid for kid, name in self.kg_entities.items() if name is None]
        if not unresolved_ids:
            return

        log.info(f'Resolving {len(unresolved_ids)} Knowledge Graph entity ID(s)')

        def scrub(text):
            # The request URL carries the API key, and some exceptions echo it back;
            # scrub it so the key can't reach the log via an error message.
            return str(text).replace(api_key, '<redacted>')

        def names_from(data):
            """The {kg_id: name} pairs in a response; ValueError if it isn't one."""
            # Name only the kind of response: its content has no business in the log.
            if not isinstance(data, dict):
                raise ValueError(f'unexpected response: a JSON {type(data).__name__}, not an object')
            if not isinstance(data.get('itemListElement', []), list):
                raise ValueError('unexpected response: itemListElement is not a list')
            names = {}
            for element in data.get('itemListElement', []):
                result = element.get('result') if isinstance(element, dict) else None
                if not isinstance(result, dict):
                    continue
                kg_id, name = result.get('@id'), result.get('name')
                if isinstance(kg_id, str) and isinstance(name, str) and name:
                    names[kg_id.replace('kg:', '')] = name
            return names

        def fetch(url):
            """Return (names, problem, give_up) for one batch request.

            A dropped connection, a body cut short, a timeout or a 5xx is retried, as it
            is usually gone a moment later. Any other HTTP error (bad key, no quota left)
            is not, and give_up says every later batch would get the same answer.
            """
            problem = None
            for delay in (0,) + self.KG_RETRY_DELAYS:
                if delay:
                    time.sleep(delay)
                try:
                    with urllib.request.urlopen(urllib.request.Request(url), timeout=10) as response:
                        return names_from(json.loads(response.read().decode('utf-8'))), None, False
                except urllib.error.HTTPError as e:
                    problem = f'HTTP error: {e.code} {e.reason}'
                    if e.code < 500:
                        return None, problem, True
                except (OSError, http.client.HTTPException) as e:
                    # URLError, a reset during the read and a socket timeout are all OSErrors;
                    # a body shorter than its Content-Length is http.client.IncompleteRead.
                    problem = f'connection error: {getattr(e, "reason", None) or repr(e)}'
                except Exception as e:
                    # A malformed response won't be better on a second try.
                    return None, f'error: {e}', False
            return None, problem, False

        # The KG API supports up to 20 IDs per request
        batch_size = 20
        batches = [unresolved_ids[i:i + batch_size] for i in range(0, len(unresolved_ids), batch_size)]
        failed = 0
        failed_in_a_row = 0
        for number, batch in enumerate(batches, start=1):
            params = urllib.parse.urlencode({'key': api_key, 'ids': batch}, doseq=True)
            # Counted before the request: one that fails may still have reached Google.
            self.kg_ids_sent += len(batch)
            names, problem, give_up = fetch(f'https://kgsearch.googleapis.com/v1/entities:search?{params}')

            if problem:
                failed += 1
                failed_in_a_row += 1
                log.warning(f'KG API {scrub(problem)}; batch {number} of {len(batches)} '
                            f'({len(batch)} IDs) left unresolved')
                # Stop when the API refuses the key, or when the network looks gone rather
                # than briefly interrupted, so an offline run doesn't wait out every batch.
                if give_up or failed_in_a_row >= self.KG_MAX_FAILED_IN_A_ROW:
                    skipped = len(batches) - number
                    if skipped:
                        failed += skipped
                        log.warning(f'Not sending the remaining {skipped} KG API batch(es)')
                    break
                continue

            failed_in_a_row = 0
            for kg_id, name in names.items():
                if kg_id in self.kg_entities:
                    self.kg_entities[kg_id] = name

        if failed:
            log.warning(f'{failed} of {len(batches)} KG API batch(es) failed; '
                        f'the IDs in them stay unresolved')
        self.kg_ids_resolved += sum(1 for kg_id in unresolved_ids if self.kg_entities[kg_id] is not None)
        resolved_count = sum(1 for v in self.kg_entities.values() if v is not None)
        log.info(f'Resolved {resolved_count}/{len(self.kg_entities)} Knowledge Graph entity ID(s)')

    def parse_profile(self, api_keys=None):
        # Databases whose table/column layout is read (build_structure) so determine_version can
        # narrow down the Chrome version. Parsing doesn't use this list; each parser checks the
        # directory listing itself.
        version_probe_databases = ['History', 'Archived History', 'Media History', 'Web Data', 'Cookies',
                                   'Login Data', 'Login Data For Account',
                                   'Extension Cookies', 'Network Action Predictor', 'DIPS']
        supported_subdirs = ['Local Storage', 'Extensions', 'File System', 'Platform Notifications', 'Network', 'Sessions', 'Service Worker', 'shared_proto_db']
        supported_jsons = ['Bookmarks', 'TransportSecurity']  # , 'Preferences']
        supported_items = version_probe_databases + supported_subdirs + supported_jsons
        log.debug(f'Supported items: {supported_items}')

        input_listing = os.listdir(self.profile_path)

        # Probe Network/ first: build_structure keeps the first copy of a database it sees,
        # and the parsers prefer Network/Cookies over a top-level Cookies when both exist.
        network_listing = []
        # Files in Network that can't be read. Each is reported, and the copy beside Network
        # is still parsed.
        network_refused = set()
        if 'Network' in input_listing:
            network_path = os.path.join(self.profile_path, 'Network')
            network_listing, network_refused = self._list_network(network_path)
            for input_file in network_listing:
                if input_file in version_probe_databases and input_file not in network_refused:
                    # Process structure from Chrome database files
                    self.build_structure(network_path, input_file)

        for input_file in input_listing:
            if input_file in version_probe_databases:
                # Process structure from Chrome database files
                self.build_structure(self.profile_path, input_file)

        # Use the structure of the input files to determine possible Chrome versions
        self.determine_version()

        if len(self.version) > 1:
            self.display_version = f'{self.version[0]}-{self.version[-1]}'
        elif len(self.version) == 1:
            self.display_version = self.version[0]
        else:
            print('Unable to determine browser version')

        log.info(f'Detected {self.browser_name} version {self.display_version}')

        log.info('Found the following supported files or directories:')
        for input_file in input_listing:
            if input_file in supported_items:
                log.info(f' - {input_file}')

        group_order = [
            "User Activity",
            "Website Storage",
            "Browser Extensions",
            "Configuration & Supporting Data",
        ]

        with self.processing_display(group_order) as driver:
            # User Activity
            driver.group("User Activity")
            if 'History' in input_listing:
                driver.run(
                    'URL', 'History', self.get_history,
                    self.profile_path, 'History', self.version, 'url',
                    display_value=f'URL records',
                    artifact='history')

                driver.run(
                    'Download', 'History_downloads', self.get_downloads,
                    self.profile_path, 'History', self.version, 'download',
                    display_value=f'Download records',
                    artifact='downloads')

            if 'shared_proto_db' in input_listing:
                driver.run(
                    'Downloads (shared_proto_db)', 'shared_proto_db downloads',
                    self.get_shared_proto_db_downloads, self.profile_path, 'shared_proto_db',
                    display_value='shared_proto_db download records',
                    artifact='downloads')

            if 'Archived History' in input_listing:
                driver.run(
                    'Archived History', 'Archived History', self.get_history,
                    self.profile_path, 'Archived History', self.version, 'url (archived)',
                    display_value='Archived URL records',
                    artifact='archived-history')

            if 'Media History' in input_listing:
                driver.run(
                    'Media History', 'Media History', self.get_media_history,
                    self.profile_path, 'Media History', self.version, 'media (playback end)',
                    display_value='Media History records',
                    artifact='media-history')

            if 'Shortcuts' in input_listing:
                driver.run(
                    'Shortcuts', 'Shortcuts', self.get_shortcuts,
                    self.profile_path, 'Shortcuts', self.version,
                    display_value='Omnibox shortcut records',
                    artifact='shortcuts')

            if 'Web Data' in input_listing:
                driver.run(
                    'Autofill', 'Autofill', self.get_autofill,
                    self.profile_path, 'Web Data', self.version,
                    display_value='Autofill records',
                    artifact='autofill')

            if 'Login Data' in input_listing:
                driver.run(
                    'Login Data', 'Login Data', self.get_login_data,
                    self.profile_path, 'Login Data', self.version,
                    display_value='Login Data records',
                    artifact='logins')

            if 'Login Data For Account' in input_listing:
                driver.run(
                    'Login Data', 'Login Data', self.get_login_data,
                    self.profile_path, 'Login Data For Account', self.version,
                    display_value='Login Data (Account) records',
                    artifact='logins')

            if 'Network Action Predictor' in input_listing:
                driver.run(
                    'Network Action Predictor', 'Network Action Predictor',
                    self.get_network_action_predictor,
                    self.profile_path, 'Network Action Predictor', self.version,
                    display_value='Omnibox prediction records',
                    artifact='network-action-predictor')

            if 'Bookmarks' in input_listing:
                driver.run(
                    'Bookmarks', 'Bookmarks', self.get_bookmarks,
                    self.profile_path, 'Bookmarks', self.version,
                    display_value='Bookmark records',
                    artifact='bookmarks')

            if 'Top Sites' in input_listing:
                driver.run(
                    'Top Sites', 'Top Sites', self.get_top_sites,
                    self.profile_path, 'Top Sites',
                    display_value='Top Sites records',
                    artifact='ntp-tiles')

            if 'Preferences' in input_listing:
                driver.run(
                    'NTP Custom Links', 'NTP Custom Links', self.get_ntp_custom_links,
                    self.profile_path, 'Preferences',
                    display_value='New Tab Page custom link records',
                    artifact='ntp-tiles')

            if 'Favicons' in input_listing:
                driver.run(
                    'Favicons', 'Favicons', self.get_favicons,
                    self.profile_path, 'Favicons',
                    display_value='Favicon-derived URL records',
                    artifact='favicons')

            if 'Sessions' in input_listing:
                driver.run(
                    'Sessions', 'Sessions', self.get_sessions,
                    self.profile_path, 'Sessions',
                    display_value='Session (SNSS) records',
                    artifact='sessions')

            # On its own, so that a problem with the Sessions folder doesn't cost these.
            profile_sessions = [name for name in self.PROFILE_SESSION_FILES if name in input_listing]
            if profile_sessions:
                driver.run(
                    'Sessions in the profile', 'Sessions in the profile', self.get_profile_sessions,
                    self.profile_path, profile_sessions,
                    display_value='Session (SNSS) records from the profile folder',
                    artifact='sessions')

            # Website Storage
            driver.group("Website Storage")

            def network_reads(name):
                # A file can be opened in a folder that can't be listed. The folder is checked
                # too, so that the artifact says it may be incomplete.
                network = os.path.join(self.profile_path, 'Network')
                if getattr(self, 'network_unlisted', False):
                    return [network, os.path.join(network, name)]
                return None
            if 'Cookies' in network_listing:
                both = 'Cookies' in network_refused and 'Cookies' in input_listing
                driver.run(
                    'Network Cookies', 'Network Cookies' if both else 'Cookies', self.get_cookies,
                    os.path.join(self.profile_path, 'Network'), 'Cookies', self.version,
                    display_value='Cookie records (Network)' if both else 'Cookie records',
                    reads=network_reads('Cookies'),
                    artifact='cookies')

            if 'Cookies' in input_listing and (
                    'Cookies' not in network_listing or 'Cookies' in network_refused):
                driver.run(
                    'Cookies', 'Cookies', self.get_cookies,
                    self.profile_path, 'Cookies', self.version,
                    display_value='Cookie records',
                    artifact='cookies')

            if self.cache_path is not None and self.cache_path != '':
                c_path, c_dir = os.path.split(self.cache_path)
                driver.run(
                    'Cache', 'Cache', self.get_cache,
                    c_path, c_dir, row_type='cache',
                    display_value='Cache records',
                    artifact='cache')

            elif 'Cache' in input_listing:
                if os.path.isdir(os.path.join(self.profile_path, 'Cache', 'Cache_Data')):
                    driver.run(
                        'Cache', 'Cache', self.get_cache,
                        os.path.join(self.profile_path, 'Cache'), 'Cache_Data', row_type='cache',
                        display_value='Cache records',
                        artifact='cache')
                else:
                    driver.run(
                        'Cache', 'Cache', self.get_cache,
                        self.profile_path, 'Cache', row_type='cache',
                        display_value='Cache records',
                        artifact='cache')
                
            for cache_dir, cache_type, cache_artifact in SECONDARY_CACHE_DIRS:
                if cache_dir in input_listing:
                    driver.run(
                        cache_dir, cache_dir, self.get_cache,
                        self.profile_path, cache_dir, row_type=f'cache ({cache_type})',
                        display_value=f'{cache_dir} records',
                        artifact=cache_artifact)

            if 'Local Storage' in input_listing:
                driver.run(
                    'Local Storage', 'Local Storage', self.get_local_storage,
                    self.profile_path, 'Local Storage',
                    display_value='Local Storage records',
                    artifact='local-storage')

            if 'Session Storage' in input_listing:
                driver.run(
                    'Session Storage', 'Session Storage', self.get_session_storage,
                    self.profile_path, 'Session Storage',
                    display_value='Session Storage records',
                    artifact='session-storage')

            if 'IndexedDB' in input_listing:
                driver.run(
                    'IndexedDB', 'IndexedDB', self.get_indexeddb,
                    self.profile_path, 'IndexedDB',
                    display_value='IndexedDB records',
                    artifact='indexeddb')

            if 'File System' in input_listing:
                driver.run(
                    'File System', 'File System', self.get_file_system,
                    self.profile_path, 'File System',
                    display_value='File System items',
                    artifact='file-system')

            if 'Platform Notifications' in input_listing:
                driver.run(
                    'Platform Notifications', 'Platform Notifications', self.get_platform_notifications,
                    self.profile_path, 'Platform Notifications',
                    display_value='Platform Notification records',
                    artifact='notifications')

            if 'Service Worker' in input_listing:
                driver.run(
                    'Service Workers', 'Service Workers', self.get_service_workers,
                    self.profile_path, 'Service Worker',
                    display_value='Service Worker registrations',
                    artifact='service-workers')

            # Browser Extensions
            driver.group("Browser Extensions")

            if 'Extensions' in input_listing:
                driver.run(
                    'Extensions', 'Extensions', self.get_extensions,
                    self.profile_path, 'Extensions',
                    display_value='Installed Extensions',
                    artifact='extensions')

            if 'Secure Preferences' in input_listing:
                driver.run(
                    'Extension Settings', 'Secure Preferences', self.get_extension_settings,
                    self.profile_path, 'Secure Preferences',
                    display_value='Extension settings entries',
                    artifact='extension-settings')

            # After Secure Preferences, whose copy is used for an extension in both.
            if 'Preferences' in input_listing:
                driver.run(
                    'Extension Settings in Preferences', 'Extension settings in Preferences',
                    self.get_extension_settings, self.profile_path, 'Preferences',
                    display_value='Extension settings entries in Preferences',
                    artifact='extension-settings')

            if 'Extension Cookies' in input_listing:
                # Workaround to cap the version at 65 for Extension Cookies, as until that
                # point it has the same database format as Cookies
                # TODO: Need to revisit this, as in v69 the structures are the same again, but
                # I don't have test data for v67 or v68 to tell when it changed back.
                ext_cookies_version = self.version
                # if min(self.version) > 65:
                #     ext_cookies_version.insert(0, 65)

                driver.run(
                    'Extension Cookies', 'Extension Cookies', self.get_cookies,
                    self.profile_path, 'Extension Cookies', ext_cookies_version,
                    display_value='Extension Cookie records',
                    artifact='extension-cookies')

            for directory in ['Extension Rules', 'Extension Scripts', 'Extension State']:
                if directory in input_listing:
                    driver.run(
                        directory, directory, self.get_unified_extension_data,
                        self.profile_path, directory,
                        display_value=f'{directory} records',
                        artifact='extension-storage')

            if 'DNR Extension Rules' in input_listing:
                driver.run(
                    'DNR Extension Rules', 'DNR Extension Rules', self.get_dnr_extension_rules,
                    self.profile_path, 'DNR Extension Rules',
                    display_value='DNR Extension Rules records',
                    artifact='dnr-rules')

            for directory in ['Local App Settings', 'Local Extension Settings',
                              'Managed Extension Settings', 'Sync App Settings', 'Sync Extension Settings']:
                if directory in input_listing:
                    driver.run(
                        directory, directory, self.get_partitioned_extension_data,
                        self.profile_path, directory,
                        display_value=f'{directory} records',
                        artifact='extension-storage')

            # Configuration & Supporting Data
            driver.group("Configuration & Supporting Data")

            if 'Preferences' in input_listing:
                driver.run(
                    'Preferences', 'Preferences', self.get_preferences,
                    self.profile_path, 'Preferences',
                    display_value='Preference items',
                    artifact='preferences')

            if 'Site Characteristics Database' in input_listing:
                driver.run(
                    'Site Characteristics', 'Site Characteristics', self.get_site_characteristics,
                    self.profile_path, 'Site Characteristics Database',
                    display_value='Site Characteristics records',
                    artifact='site-characteristics')

            if 'Sync Data' in input_listing:
                driver.run(
                    'Sync Data', 'Sync Data', self.get_sync_data,
                    self.profile_path, 'Sync Data',
                    display_value='Sync Data records',
                    artifact='sync-data')

            sync_metadata_files = [
                file_name for file_name in ('Web Data', 'Account Web Data', 'Login Data', 'Login Data For Account',
                                            'History', 'Bookmarks', 'AccountBookmarks')
                if file_name in input_listing]
            if sync_metadata_files:
                driver.run(
                    'Sync metadata', 'Sync metadata', self.get_sync_metadata_files,
                    self.profile_path, sync_metadata_files,
                    display_value='Sync metadata records',
                    artifact='sync-data')

            if 'TransportSecurity' in network_listing:
                both = 'TransportSecurity' in network_refused and 'TransportSecurity' in input_listing
                driver.run(
                    'Network HSTS', 'Network HSTS' if both else 'HSTS', self.get_transport_security,
                    os.path.join(self.profile_path, 'Network'), 'TransportSecurity',
                    display_value='HSTS records (Network)' if both else 'HSTS records',
                    reads=network_reads('TransportSecurity'),
                    artifact='hsts')

            if 'TransportSecurity' in input_listing and (
                    'TransportSecurity' not in network_listing or 'TransportSecurity' in network_refused):
                driver.run(
                    'HSTS', 'HSTS', self.get_transport_security,
                    self.profile_path, 'TransportSecurity',
                    display_value='HSTS records',
                    artifact='hsts')

            if 'DIPS' in input_listing:
                driver.run(
                    'DIPS Popups', 'DIPS Popups', self.get_dips_popups,
                    self.profile_path, 'DIPS', self.version,
                    display_value='DIPS Popup records',
                    artifact='dips')

                driver.run(
                    'DIPS', 'DIPS', self.get_dips,
                    self.profile_path, 'DIPS', self.version,
                    display_value='DIPS records',
                    artifact='dips')

            # Hosts are recovered by hashing hosts from the artifacts parsed above (like
            # HSTS), so these stay after them.
            if 'BrowsingTopicsSiteData' in input_listing:
                driver.run(
                    'Browsing Topics', 'Browsing Topics', self.get_browsing_topics,
                    self.profile_path, 'BrowsingTopicsSiteData',
                    display_value='Browsing Topics records',
                    artifact='browsing-topics')

            if 'BrowsingTopicsState' in input_listing:
                driver.run(
                    'Browsing Topics Epochs', 'Browsing Topics Epochs', self.get_browsing_topics_epochs,
                    self.profile_path, 'BrowsingTopicsState',
                    display_value='Browsing Topics Epoch records',
                    artifact='browsing-topics')

        # After every parser, so that it doesn't depend on which of them ran, and before the
        # key is dropped, as password sync metadata is encrypted with it.
        try:
            self.apply_sync_states()
        except Exception as e:
            log.exception(f' - Could not read the sync state of records: {utils.describe_exception(e)}')

        # Destroy the cached key so that JSON serialization doesn't
        # have a cardiac arrest on the non-unicode binary data.
        self.cached_key = None

        # Resolve Knowledge Graph entity IDs to human-readable names
        if api_keys is None:
            api_keys = {}
        self.resolve_kg_entities(api_keys.get('kg_api_key'))

        # Enrich URLItems with resolved KG names and build display strings
        def _resolve_ids(id_list):
            """Convert list of 'kg_id:weight' strings to 'name (weight)' display strings."""
            items = []
            for raw in id_list:
                if ':' in raw:
                    kg_id, weight = raw.rsplit(':', 1)
                else:
                    kg_id, weight = raw, ''
                name = self.kg_entities.get(kg_id) or kg_id
                items.append(f'{name} ({weight})' if weight else name)
            return ', '.join(items)

        for artifact in self.parsed_artifacts:
            if isinstance(artifact, Chrome.URLItem):
                if artifact.category_ids:
                    artifact.categories_str = _resolve_ids(artifact.category_ids)
                if artifact.entity_ids:
                    artifact.entities_str = _resolve_ids(artifact.entity_ids)

        self.parsed_artifacts.sort(key=timeline_sort_key)
        self.parsed_storage.sort()

    class URLItem(WebBrowser.URLItem):
        def decode_transition(self, versions=None):
            self.transition_friendly = utils.decode_page_transition(self.transition, versions)

        def decode_source(self, browser_name=None, versions=None):
            """Replace the visit_source number with its label.

            Visit sources 6 and 7 mean different things in Edge before Chrome 140 and in
            Chromium from 140 on, so browser_name and the profile's possible Chrome
            versions decide which applies. When they can't (an Edge profile that could be
            140+, or no version), the label gives both meanings with the number.
            """
            raw = self.visit_source

            if browser_name == 'Edge' and raw in chrome_enums.EDGE_VISIT_SOURCE:
                edge_label = chrome_enums.EDGE_VISIT_SOURCE[raw]
                if versions and max(versions) < chrome_enums.CHROMIUM_VISIT_SOURCE_6_7_VERSION:
                    self.visit_source = edge_label
                else:
                    self.visit_source = (f'[Ambiguous {raw}: {edge_label} (Edge before 140) or '
                                         f'{chrome_enums.VISIT_SOURCE[raw]} (Chromium 140+)]')
            elif raw in chrome_enums.VISIT_SOURCE:
                self.visit_source = chrome_enums.VISIT_SOURCE[raw]

    class DownloadItem(WebBrowser.DownloadItem):
        def __init__(
                self, profile, download_id, url, received_bytes, total_bytes, state, full_path=None, start_time=None,
                end_time=None, target_path=None, current_path=None, opened=None, danger_type=None,
                interrupt_reason=None, etag=None, last_modified=None, chain_index=None, interrupt_reason_friendly=None,
                danger_type_friendly=None, state_friendly=None, status_friendly=None, **extra_fields):
            WebBrowser.DownloadItem.__init__(
                self, profile, download_id, url, received_bytes, total_bytes, state, full_path=full_path,
                start_time=start_time, end_time=end_time, target_path=target_path, current_path=current_path,
                opened=opened, danger_type=danger_type, interrupt_reason=interrupt_reason, etag=etag,
                last_modified=last_modified, chain_index=chain_index,
                interrupt_reason_friendly=interrupt_reason_friendly, danger_type_friendly=danger_type_friendly,
                state_friendly=state_friendly, status_friendly=status_friendly, **extra_fields)

        def _unknown_code(self, kind, code, unknown_codes):
            """Note a code Hindsight can't decode.

            With unknown_codes (a Counter), count it there so the caller can log one line
            per distinct code with log_unknown_download_codes; without, log it now.
            """
            if unknown_codes is not None:
                unknown_codes[(kind, code)] += 1
            else:
                log.error(f' - Error decoding {kind} {code} for download "{self.url}"')

        def decode_interrupt_reason(self, unknown_codes=None):
            interrupts = chrome_enums.DOWNLOAD_INTERRUPT_REASON

            if self.interrupt_reason in list(interrupts.keys()):
                self.interrupt_reason_friendly = interrupts[self.interrupt_reason]
            elif self.interrupt_reason is None:
                self.interrupt_reason_friendly = None
            else:
                # Keep the number so the value can still be looked up in Chromium's source.
                self.interrupt_reason_friendly = f'[Error - Unknown Interrupt Code: {self.interrupt_reason}]'
                self._unknown_code('interrupt code', self.interrupt_reason, unknown_codes)

        def decode_danger_type(self, unknown_codes=None):
            dangers = chrome_enums.DOWNLOAD_DANGER_TYPE

            if self.danger_type in list(dangers.keys()):
                self.danger_type_friendly = dangers[self.danger_type]
            elif self.danger_type is None:
                self.danger_type_friendly = None
            else:
                self.danger_type_friendly = f'[Error - Unknown Danger Code: {self.danger_type}]'
                self._unknown_code('danger code', self.danger_type, unknown_codes)

        def decode_download_state(self, unknown_codes=None):
            states = chrome_enums.DOWNLOAD_STATE

            if self.state in list(states.keys()):
                self.state_friendly = states[self.state]
            else:
                self.state_friendly = f'[Error - Unknown State: {self.state}]'
                self._unknown_code('download state', self.state, unknown_codes)

        def create_friendly_status(self):
            try:
                status = "%s -  %i%% [%i/%i]" % \
                         (self.state_friendly, (float(self.received_bytes) / float(self.total_bytes)) * 100,
                          self.received_bytes, self.total_bytes)
            except ZeroDivisionError:
                status = "%s -  %i bytes" % (self.state_friendly, self.received_bytes)
            except:
                status = "[parsing error]"
                log.error(" - Error creating friendly status message for download '{}'".format(self.url))
            self.status_friendly = status
