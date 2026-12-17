# -*- coding: utf-8 -*-
import datetime
import logging
import math
import os
import sqlite3

from pyhindsight import utils
from pyhindsight.browsers.webbrowser import (
    ParseFailures, WebBrowser, timeline_sort_key)

log = logging.getLogger(__name__)


# Safari stores times as seconds since this date, as a REAL ("Mac absolute time").
MAC_EPOCH = datetime.datetime(2001, 1, 1, tzinfo=datetime.UTC)

# history_visits.origin values. Forensic tools such as APOLLO read 0 as a visit made on this
# device and 1 as one synced from another iCloud device, but Apple doesn't document it and
# it hasn't been confirmed on test data. So the stored number is shown, with a hedged meaning.
SAFARI_VISIT_ORIGINS = {
    0: 'Origin 0 (reportedly this device)',
    1: 'Origin 1 (reportedly synced from another device)',
}


def mac_absolute_to_datetime(value, timezone=None):
    """Convert Mac absolute time to a datetime, or None if it is not a usable time.

    utils.to_datetime() works out a number's unit and epoch from its size, and one of
    these (634783160.97, in 2021) is the same size as a Unix time in 1990. The epoch is
    known here, so it is applied directly.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    try:
        result = MAC_EPOCH + datetime.timedelta(seconds=value)
        if timezone is not None:
            result = result.astimezone(timezone)
    except (OverflowError, ValueError):
        return None
    # Seconds is the unit; a fraction the value holds is still written, and none is added.
    return utils.with_precision(result, 's')


def _text(value):
    """`value` as text. Text that is not UTF-8 arrives as bytes; its odd bytes are escaped."""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode('utf-8', errors='backslashreplace')
    return value if value is None else str(value)


class Safari(WebBrowser):
    """Safari on macOS and iOS. Both keep visits in the same History.db."""

    # `version` is History.db's schema version (PRAGMA user_version), not Safari's.
    version_is_browser_version = False

    def __init__(self, profile_path, browser_name=None, cache_path=None, version=None, timezone=None,
                 no_copy=None, temp_dir=None, artifact_filter=None):
        WebBrowser.__init__(
            self, profile_path, browser_name=browser_name or 'Safari', cache_path=cache_path,
            version=version, timezone=timezone, structure={}, no_copy=no_copy, temp_dir=temp_dir,
            artifact_filter=artifact_filter)

    def _open(self, path, database):
        """Open a copy of a profile database, or return None if it could not be opened."""
        return utils.open_sqlite_db(self, path, database) or None

    def determine_version(self, path, database='History.db'):
        # History.db doesn't record Safari's version, only its own schema version.
        conn = self._open(path, database)
        if not conn:
            return
        try:
            user_version = conn.execute('PRAGMA user_version').fetchone()['user_version']
            if user_version:
                self.version.append(user_version)
                self.display_version = f'History.db schema v{user_version}'
                log.info(f' - {database} user_version: {user_version}')
        except sqlite3.Error as e:
            log.warning(f' - Could not read {database} user_version: {e}')
        finally:
            conn.close()

    @staticmethod
    def _read_table(conn, table, unparsed, source):
        """Yield a table's rows, reporting a failure partway instead of raising it.

        SELECT * because the columns differ between versions (history_items gained
        status_code with iOS 15, for one); callers use .get() on each row.
        """
        try:
            yield from conn.execute(f'SELECT * FROM {table}')
        except sqlite3.Error as e:
            unparsed.source(source, f'{table}: {e}')

    def get_history(self, path, database='History.db', row_type='url'):
        log.info(f'History items from {database}:')
        if not os.path.exists(os.path.join(path, database)):
            # Only when Safari was chosen for a folder (-b Safari, or in the GUI):
            # detection finds Safari profiles by this file.
            utils.note_open_failure(
                self, path, database, 'not found, so this folder may not be a Safari profile; '
                'check the browser type chosen for it')
            return None
        conn = self._open(path, database)
        if not conn:
            return None

        unparsed = ParseFailures('history')
        source_item = utils.relpath(os.path.join(path, database), self.profile_path)
        results = []
        try:
            try:
                tables = {row['name'] for row in conn.execute(
                    "SELECT name FROM sqlite_schema WHERE type = 'table'")}
            except sqlite3.Error as e:
                utils.note_open_failure(self, path, database, e)
                return None
            if 'history_visits' not in tables:
                # Other programs have a History.db too, so say what is wrong with this one.
                utils.note_open_failure(
                    self, path, database, 'no history_visits table; this may not be a Safari database')
                return None

            # The two tables are read separately rather than joined, so a visit whose page
            # is missing is still reported.
            items = {row.get('id'): row for row in
                     self._read_table(conn, 'history_items', unparsed, source_item)}
            visits = list(self._read_table(conn, 'history_visits', unparsed, source_item))

            visit_urls = {}
            last_visit_times = {}
            for visit in visits:
                item_id = visit.get('history_item')
                visit_urls[visit.get('id')] = _text(items.get(item_id, {}).get('url'))
                visit_time = mac_absolute_to_datetime(visit.get('visit_time'), self.timezone)
                # Two times in the same zone compare by clock time, so in the hour that
                # repeats when clocks go back the later visit can look earlier; compare in UTC.
                if visit_time and (item_id not in last_visit_times
                                   or visit_time.astimezone(datetime.UTC)
                                   > last_visit_times[item_id].astimezone(datetime.UTC)):
                    last_visit_times[item_id] = visit_time

            for visit in visits:
                results.append(self._build_visit(
                    visit, items, visit_urls, last_visit_times, source_item, row_type))

            # If a table could not be read in full, a page's visits may be in the lost part.
            if not unparsed.sources:
                pages_without_visits = len(
                    set(items) - {visit.get('history_item') for visit in visits})
                unparsed.record_batch(
                    source_item, f'{pages_without_visits} pages in history_items have no visit, so '
                    f'no time to report them at', pages_without_visits)

        finally:
            conn.close()

        self.parsed_artifacts.extend(results)
        return unparsed.result(len(results))

    def get_history_deletions(self, path, database='History.db'):
        """One record per row of history_tombstones, Safari's record of deleted history.

        Safari keeps these so that a deletion reaches the user's other devices through
        iCloud. Apple doesn't document the table, and no public source checked against
        real data says what start_time and end_time mark: the period whose history was
        deleted, when it was deleted, or both. So both are shown as stored, and the
        record is placed at end_time, which is named as such rather than as a deletion time.
        """
        log.info(f'Deleted history records from {database}:')
        conn = self._open(path, database)
        if not conn:
            return None

        unparsed = ParseFailures('history deletions')
        source_item = utils.relpath(os.path.join(path, database), self.profile_path)
        results = []
        try:
            try:
                tables = {row['name'] for row in conn.execute(
                    "SELECT name FROM sqlite_schema WHERE type = 'table'")}
            except sqlite3.Error as e:
                utils.note_open_failure(self, path, database, e)
                return None
            if 'history_visits' not in tables:
                # Not a Safari database; get_history reports it as failed.
                log.info(f' - {database} has no history_visits table, so its deletions are not read')
                return 0
            if 'history_tombstones' not in tables:
                # Safari before version 15.
                log.info(f' - {database} has no history_tombstones table')
                return 0
            for row in self._read_table(conn, 'history_tombstones', unparsed, source_item):
                results.append(self._build_deletion(row, source_item))
        finally:
            conn.close()

        self.parsed_artifacts.extend(results)
        return unparsed.result(len(results))

    def _describe_time(self, name, value):
        converted = mac_absolute_to_datetime(value, self.timezone)
        if converted is None:
            return f'{name} could not be read (stored value: {value!r})'
        return f'{name} {converted.isoformat()} (stored value: {value!r})'

    def _build_deletion(self, row, source_item):
        end_time = mac_absolute_to_datetime(row.get('end_time'), self.timezone)
        details = [self._describe_time('start_time', row.get('start_time')),
                   self._describe_time('end_time', row.get('end_time'))]
        # Every other column the table has in this version; the URL has its own field.
        for column in sorted(set(row) - {'start_time', 'end_time', 'url'}):
            value = row.get(column)
            if value is not None:
                details.append(f'{column} {_text(value) if isinstance(value, (bytes, bytearray)) else value!r}')
        record = Safari.HistoryDeletionItem(
            profile=self.profile_path, timestamp=end_time, url=_text(row.get('url')),
            tombstone_id=row.get('id'), value='; '.join(details))
        record.source_item = source_item
        return record

    def _build_visit(self, visit, items, visit_urls, last_visit_times, source_item, row_type):
        item_id = visit.get('history_item')
        item = items.get(item_id)
        raw_time = visit.get('visit_time')
        visit_time = mac_absolute_to_datetime(raw_time, self.timezone)
        redirect_source = visit.get('redirect_source')
        redirect_destination = visit.get('redirect_destination')

        notes = []
        if visit_time is None:
            notes.append(f'Visit time could not be read (stored value: {raw_time!r})')
        elif (visit_time - MAC_EPOCH).total_seconds() != raw_time:
            # A datetime stops at microseconds, and the stored number can be finer.
            notes.append(f'Visit time rounded to the microsecond (stored value: {raw_time!r})')
        if item is None:
            notes.append(f'URL unknown: history_items record {item_id} is missing or could not be read')
        elif not item.get('url'):
            notes.append(f'URL unknown: history_items record {item_id} has no URL')
        if redirect_source is not None:
            notes.append(f'Redirected from: {visit_urls.get(redirect_source) or f"visit {redirect_source}"}')
        if redirect_destination is not None:
            notes.append(
                f'Redirected to: {visit_urls.get(redirect_destination) or f"visit {redirect_destination}"}')
        if visit.get('load_successful') == 0:
            notes.append('Page did not load successfully')
        if visit.get('http_non_get'):
            notes.append('Request was not a GET')
        if visit.get('synthesized'):
            notes.append('Marked as synthesized by Safari')

        origin = visit.get('origin')
        row = Safari.URLItem(
            profile=self.profile_path,
            visit_id=visit.get('id'),
            url=_text(item.get('url')) if item else None,
            title=_text(visit.get('title')),
            visit_time=visit_time,
            last_visit_time=last_visit_times.get(item_id),
            visit_count=item.get('visit_count') if item else None,
            typed_count=None,  # not recorded, nor are transition and hidden
            from_visit=redirect_source,
            transition=None,
            hidden=None,
            favicon_id=None,
            visit_source=(None if origin is None
                          else SAFARI_VISIT_ORIGINS.get(origin, f'Origin {origin} (unknown)')),
        )
        row.row_type = row_type
        row.source_item = source_item
        # Not in interpretation: that is the plugins' field, and some skip a row that has one.
        row.value = '; '.join(notes) or None
        return row

    def parse_profile(self):
        try:
            input_listing = os.listdir(self.profile_path)
        except OSError as e:
            log.error(f'Unable to read Safari profile {self.profile_path}: {e}')
            return

        # Before the display starts, so that its first frame has the schema version.
        if 'History.db' in input_listing:
            self.determine_version(self.profile_path, 'History.db')

        with self.processing_display(['User Activity']) as driver:
            driver.group('User Activity')
            # Run even without History.db, so the run reports it as failed and why,
            # rather than finishing with no records and no reason.
            driver.run(
                'URL records', 'History.db', self.get_history,
                self.profile_path, 'History.db',
                display_value='URL records',
                artifact='history')
            # Only with History.db: without it, the row above already says what is wrong.
            if 'History.db' in input_listing:
                driver.run(
                    'Deleted history records', 'History.db tombstones', self.get_history_deletions,
                    self.profile_path, 'History.db',
                    display_value='Deleted history records',
                    artifact='history')

        self.parsed_artifacts.sort(key=timeline_sort_key)

    class URLItem(WebBrowser.URLItem):
        browser_family = 'Safari'

    class HistoryDeletionItem(WebBrowser.HistoryItem):
        """A row of history_tombstones. `timestamp` is its end_time; see get_history_deletions."""
        browser_family = 'Safari'

        def __init__(self, profile, timestamp, url, tombstone_id, value):
            super().__init__('history deletion', timestamp=timestamp, profile=profile, url=url,
                             name='Deleted history', value=value)
            self.tombstone_id = tombstone_id
