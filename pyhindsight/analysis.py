import datetime
import importlib
import collections
import json
import re
import logging
import math
import os
import sqlite3
import sys
import time
import xlsxwriter
import xlsxwriter.worksheet

from pyhindsight import __version__
from pyhindsight.artifact_filter import ArtifactFilter
from pyhindsight.browsers import chromium_schema_versions, firefox_schema_versions
from pyhindsight.browsers.chrome import Chrome
from pyhindsight.browsers.firefox import Firefox
from pyhindsight.browsers.safari import Safari
from pyhindsight.browsers.webbrowser import (
    ARTIFACT_STATUS_FAILED, ARTIFACT_STATUS_SKIPPED, PluginDisplay, WebBrowser,
    resolve_progress_mode, timeline_sort_key, utc_instant)
from pyhindsight.lib import etag
from pyhindsight.utils import (SQLITE_SIDECAR_SUFFIXES, describe_outside_link, friendly_date, is_link,
                               normalize_profile_path, outside_link, parse_timezone,
                               relpath_inside, to_datetime)
import pyhindsight.plugins
import rich.console

log = logging.getLogger(__name__)

class NoneSafeWorksheet(xlsxwriter.worksheet.Worksheet):
    """Worksheet that renders a None value as an empty (but still formatted) cell.

    xlsxwriter's typed writers raise on None: write_string() does len(None) and
    write_number() does isnan(None). The XLSX sheets are written column by column
    inside a single try/except per row, so an unguarded None used to abort the row
    *partway through*: the columns already written stayed in place and every column
    after it was silently dropped, leaving a truncated row that still looked complete.

    None is legitimate in this data rather than a parsing failure. Firefox stores NULL
    in moz_places.title (it has no empty-string titles at all), and items read from
    flat JSON (such as an extension's DNR rules.json) have no LevelDB seq or offset.
    Those are absences at the source, so they are written as empty cells instead of
    being coerced to '' or 0, which would invent a value the artifact does not contain.

    It also marks strings cut to fit Excel's limit of 32,767 UTF-16 units per cell.
    xlsxwriter truncates an over-length string on its own but says nothing in the
    cell, so a reader has no way to tell the value is incomplete. Cutting it here
    and ending it with a suffix makes the truncation visible in the output.
    """

    # Excel's per-cell limit in UTF-16 code units.
    MAX_CELL_LENGTH = 32767
    TRUNCATION_SUFFIX = '<TRUNCATED>'

    def __init__(self):
        super().__init__()
        for bytes_type in (bytes, bytearray, memoryview):
            self.add_write_handler(bytes_type, NoneSafeWorksheet._write_bytes)

    # convert_cell_args preserves the base class's support for A1 notation.
    @xlsxwriter.worksheet.convert_cell_args
    def write_string(self, row, col, string=None, cell_format=None):
        if string is None:
            return self.write_blank(row, col, None, cell_format)
        return super().write_string(row, col, string, cell_format)

    @staticmethod
    def cell_text(value):
        """A non-text value from a text column, as the text the cell shows.

        SQLite doesn't enforce column types, so a damaged or edited database can leave
        a number or a BLOB in a column Chrome only writes text to. A number would stop
        the row partway (len() raises), and bytes would get past write_string and then
        fail the whole workbook when it is saved. Bytes are shown as Python's escaped
        form (b'...'), which keeps every byte and marks the value as binary; anything
        else as str(). Only the cell changes: the parsed value, and JSONL and SQLite,
        keep the original.
        """
        if isinstance(value, (bytes, bytearray, memoryview)):
            # Every byte is at least one character in the escaped form, so a value
            # longer than the cell is cut first and the escaped copy stays small.
            # _write_string still marks it truncated.
            return repr(bytes(value[:NoneSafeWorksheet.MAX_CELL_LENGTH]))
        return str(value)

    def _write_bytes(self, row, col, *args):
        # Registered for write(): xlsxwriter would otherwise try float() on bytes, so
        # b'123' became the number 123 and b'nan' raised, before _write_string ran.
        return self.write_string(row, col, *args)

    def _write_token_as_string(self, token, row, col, *args):
        # write() sends every str here to pick a cell type. Turning off
        # strings_to_formulas only covers a leading "="; xlsxwriter still writes a
        # string that starts with "{=" and ends with "}" as an array formula, and
        # these strings come from the evidence (a page title, URL or stored value).
        # Anything it would make a formula is written as text instead. Hindsight
        # writes no formulas, and write_formula() is untouched if one is ever needed.
        if token.startswith('{=') and token.endswith('}') or (
                self.strings_to_formulas and token.startswith('=')):
            return self._write_string(row, col, *args)
        return super()._write_token_as_string(token, row, col, *args)

    def _write_string(self, row, col, string, cell_format=None):
        # write_string() and write()'s string branch both funnel through here, so
        # patching this one spot marks truncation for every string-writing path.
        if not isinstance(string, str):
            string = self.cell_text(string)
        max_units = self.MAX_CELL_LENGTH
        # Each code point costs at most two units, so short strings always fit.
        if len(string) > max_units // 2 and (
            len(string) > max_units or len(string.encode('utf-16-le', 'surrogatepass')) // 2 > max_units
        ):
            remaining = max_units - len(self.TRUNCATION_SUFFIX)
            for index, char in enumerate(string):
                remaining -= 2 if ord(char) > 0xFFFF else 1
                if remaining < 0:
                    string = string[:index] + self.TRUNCATION_SUFFIX
                    break
        return super()._write_string(row, col, string, cell_format)

    @xlsxwriter.worksheet.convert_cell_args
    def write_number(self, row, col, number=None, cell_format=None):
        if number is None:
            return self.write_blank(row, col, None, cell_format)
        return super().write_number(row, col, number, cell_format)


# Rows in one .xlsx worksheet. Past this, xlsxwriter's write methods return -1 and leave
# the cell out of the file without raising. Module-level so tests can lower it.
XLSX_MAX_ROWS = 1048576


class RolloverWorksheet(object):
    """A worksheet that continues onto "Name (2)", "Name (3)", ... once it is full.

    xlsxwriter does not raise when a row is past the end of the sheet: the write
    returns -1 and the cell is simply not in the workbook, so a large Timeline or
    Storage sheet used to lose its tail with nothing logged (#359). The XLSX writers
    keep one running row number per collection; this maps that number onto the sheet
    with room for it. The title bar, column headers, column widths and frozen panes are
    repeated on every continuation, and each sheet gets its own autofilter.

    Rows before ``header_rows`` are the header and are written to every sheet. A merged
    range in the data must fit on one sheet, which holds for the single-row group
    headers these writers use.
    """

    def __init__(self, workbook, name, continuation_name, header_rows=2):
        self._workbook = workbook
        self._name = name
        self._continuation_name = continuation_name
        self._header_rows = header_rows
        self._rows_per_sheet = XLSX_MAX_ROWS - header_rows
        self._setup = []
        self.sheets = [workbook.add_worksheet(name)]

    def _locate(self, row, add_sheets=True):
        """Return the sheet index and the row on that sheet for a running row number."""
        if row < self._header_rows:
            return None, row
        index, offset = divmod(row - self._header_rows, self._rows_per_sheet)
        while add_sheets and index >= len(self.sheets):
            self._add_continuation()
        return index, self._header_rows + offset

    def _add_continuation(self):
        name = self._continuation_name(self._name)
        log.warning(f'XLSX sheet "{self.sheets[-1].name}" reached {XLSX_MAX_ROWS:,} rows; '
                    f'continuing on "{name}"')
        sheet = self._workbook.add_worksheet(name)
        for method, args, kwargs in self._setup:
            getattr(sheet, method)(*args, **kwargs)
        self.sheets.append(sheet)

    def _on_every_sheet(self, method, args, kwargs=None):
        kwargs = kwargs or {}
        self._setup.append((method, args, kwargs))
        result = 0
        for sheet in self.sheets:
            result = getattr(sheet, method)(*args, **kwargs)
        return result

    def _write(self, method, row, col, args):
        index, sheet_row = self._locate(row)
        if index is None:
            return self._on_every_sheet(method, (row, col) + args)
        return getattr(self.sheets[index], method)(sheet_row, col, *args)

    @xlsxwriter.worksheet.convert_cell_args
    def write(self, row, col, *args):
        return self._write('write', row, col, args)

    @xlsxwriter.worksheet.convert_cell_args
    def write_string(self, row, col, *args):
        return self._write('write_string', row, col, args)

    @xlsxwriter.worksheet.convert_cell_args
    def write_number(self, row, col, *args):
        return self._write('write_number', row, col, args)

    @xlsxwriter.worksheet.convert_range_args
    def merge_range(self, first_row, first_col, last_row, last_col, *args):
        if last_row < self._header_rows:
            return self._on_every_sheet('merge_range', (first_row, first_col, last_row, last_col) + args)
        index, sheet_row = self._locate(first_row)
        return self.sheets[index].merge_range(
            sheet_row, first_col, sheet_row + last_row - first_row, last_col, *args)

    def set_column(self, *args, **kwargs):
        return self._on_every_sheet('set_column', args, kwargs)

    def freeze_panes(self, *args, **kwargs):
        return self._on_every_sheet('freeze_panes', args, kwargs)

    @xlsxwriter.worksheet.convert_range_args
    def autofilter(self, first_row, first_col, last_row, last_col):
        """Filter from the header row to ``last_row``, or to the end of each full sheet."""
        index, sheet_row = self._locate(last_row, add_sheets=False)
        if index is None:
            index, sheet_row = 0, last_row
        result = 0
        for i, sheet in enumerate(self.sheets):
            sheet_last = sheet_row if i == index else XLSX_MAX_ROWS - 1
            result = sheet.autofilter(first_row, first_col, min(sheet_last, XLSX_MAX_ROWS - 1), last_col)
        return result


def profile_relative_path(source, profile):
    """A record's source path relative to its profile: the record's ``source_item``.

    Profile + source_item together form the full path, the convention the Timeline has
    always used. Records that carry an absolute ``source_path`` (storage, Service
    Worker, extension and sync data) get their source_item from it here, so XLSX, SQLite
    and JSONL all show the same value: the XLSX sheets used to show this relative form
    while SQLite and JSONL had only the absolute one.

    Falls back to the absolute path when the source is not under the profile (or is on
    a different drive), and returns None when there is no source path at all.
    """
    if not source:
        return None
    if profile:
        # Under the profile only if no .. leads out of it; see relpath_inside.
        rel = relpath_inside(source, profile)
        if rel is not None:
            return rel
    return source


def media_message(item):
    """Describe a media playback record. Every output uses this, so they can't differ."""
    def field(name, default=None):
        return getattr(item, name, None) or default

    # watch_time carries its own leading space
    message = f'Watched{field("watch_time", " for an unknown time")} on {field("source_title") or field("url")} '
    # A playback with no matching session has none of these, so there is no ending to report
    if field('source_title') or field('position') or field('media_duration'):
        message += f'(ending at {field("position", "unknown")}/{field("media_duration", "unknown")}) '
    return message + (f'[has_video: {getattr(item, "has_video", None)}; '
                      f'has_audio: {getattr(item, "has_audio", None)}]')


class HindsightEncoder(json.JSONEncoder):
    """This JSONEncoder translates several Hindsight HistoryItem classes into
    JSON objects for use in the JSONL output format. It also makes changes
    to field names and values to more closely align with Plaso
    (https://github.com/log2timeline/plaso) output for easier use with
    Timesketch (https://github.com/google/timesketch/).
    """

    _warned_unhandled = set()

    @classmethod
    def warn_unhandled(cls, class_name, data_type):
        """Warn once that a record class has no encoder branch of its own.

        The record is still written, with fields as-is and a data_type derived from its
        row_type, but nobody chose that shape deliberately -- so it says so rather than
        looking like a considered format.
        """
        if class_name in cls._warned_unhandled:
            return
        cls._warned_unhandled.add(class_name)
        log.warning(
            f'{class_name} has no HindsightEncoder branch; its records are written '
            f'generically as "{data_type}". Add a branch to control their shape.')

    @staticmethod
    def promote_timestamp(item, field, description):
        """Use `field` as the record's datetime when it holds one.

        These records carry their time in a field of their own rather than in
        `timestamp`, so without this they all take base_encoder's epoch placeholder and
        land in 1970. Where the field is absent the placeholder stands, labelled the way
        the other timeless records are rather than asserting a 1970 event.
        """
        value = item.get(field)
        if value:
            item['datetime'] = value
            item['timestamp_desc'] = description
        else:
            item['timestamp_desc'] = 'Not a time'
        return item

    @staticmethod
    def tile_message(label, item):
        """A New Tab Page tile's message: label "title" (url) [value].

        A NULL title or URL is left out rather than shown as "" or None; an empty string
        Chrome stored is still quoted.
        """
        message = label
        if item.get('title') is not None:
            message += f' "{item["title"]}"'
        if item.get('url') is not None:
            message += f' ({item["url"]})'
        if item.get('value'):
            message += f' [{item["value"]}]'
        return message

    @staticmethod
    def base_encoder(history_item):
        item = {'source_short': 'WEBHIST', 'source_long': 'Chrome History',
                'parser': f'hindsight/{__version__}'}
        fields = getattr(history_item, '__dict__', None)
        if fields is None:
            # Not a record object. Anything without a __dict__ reaching here used
            # to raise AttributeError out of json.dumps, which loses every record
            # still to be written rather than the one that was odd.
            item['value'] = str(history_item)
            item['datetime'] = '1970-01-01T00:00:00.000000+00:00'
            return item

        for key, value in list(fields.items()):
            # Drop any keys that have None as value
            if value is None:
                continue

            # A private attribute is the record's own working state (a cache entry's
            # body and reader metadata), not a field of its output.
            if isinstance(key, str) and key.startswith('_'):
                continue

            if key == 'interpretation' and value == '':
                continue

            if isinstance(value, datetime.datetime):
                value = value.isoformat()

            # JSONL requires utf-8 encoding
            if isinstance(value, bytes) or isinstance(value, bytearray):
                value = value.decode('utf-8', errors='replace')

            if isinstance(key, bytes) or isinstance(key, bytearray):
                key = key.decode('utf-8', errors='replace')

            item[key] = value

        if item.get('timestamp'):
            item['datetime'] = item['timestamp']
            del(item['timestamp'])
        else:
            item['datetime'] = '1970-01-01T00:00:00.000000+00:00'

        return item

    @staticmethod
    def json_safe(value):
        """Coerce one field value into something json can write."""
        if isinstance(value, datetime.datetime):
            return value.isoformat()
        if isinstance(value, (bytes, bytearray)):
            return value.decode('utf-8', errors='replace')
        return value

    @staticmethod
    def value_encoder(obj):
        """Encode an object that is a field value rather than a record.

        Only records carry the source/parser envelope. Giving one to a value made
        ccl's CacheKey and CachedMetadata read as though each were its own history
        record, nested inside the cache entry that owns them: source_long said
        'Chrome History', datetime said 1970, and they carried a data_type and a
        message of their own. Their field names leaked too, since a foreign class
        names its internals with a leading underscore.
        """
        fields = getattr(obj, '__dict__', None)
        if fields is not None:
            return {str(key).lstrip('_'): HindsightEncoder.json_safe(value)
                    for key, value in fields.items() if value is not None}

        # Classes using __slots__ have no __dict__; several of ccl's are mappings
        # or sequences, which str() would flatten into an unparseable repr.
        if isinstance(obj, collections.abc.Mapping):
            return {str(key).lstrip('_'): HindsightEncoder.json_safe(value)
                    for key, value in obj.items()}
        if (isinstance(obj, collections.abc.Sequence)
                and not isinstance(obj, (str, bytes, bytearray))):
            return [HindsightEncoder.json_safe(value) for value in obj]
        return str(obj)

    @staticmethod
    def apply_browser_family(item, family):
        """Name a record's data_type and source_long for the browser that made it.

        The branches below write Chrome's names, which held while Hindsight read
        only Chrome. A Firefox record keeps the same shape under its own names
        (`firefox:cookie:entry`, 'Firefox Cookies'), the namespace plaso gives
        Firefox, so a mixed run can be split by browser. Names are by engine family,
        not variant: Edge and Brave stay `chrome:`, Tor is `firefox:`.
        Safari's are `safari:`.
        """
        if not family or family == 'Chrome':
            return item
        data_type = item.get('data_type')
        if isinstance(data_type, str) and data_type.startswith('chrome:'):
            item['data_type'] = f'{family.lower()}:{data_type[len("chrome:"):]}'
        source_long = item.get('source_long')
        if isinstance(source_long, str) and source_long.startswith('Chrome '):
            item['source_long'] = f'{family} {source_long[len("Chrome "):]}'
        return item

    def default(self, obj):
        encoded = self.encode_object(obj)
        # Only records carry a browser_family; a field value passed through here
        # does not, and keeps whatever it encoded to.
        family = getattr(obj, 'browser_family', None)
        if family and isinstance(encoded, dict):
            HindsightEncoder.apply_browser_family(encoded, family)
        # A record that names its source by absolute source_path gets the same
        # profile-relative source_item the XLSX and SQLite outputs carry.
        if (hasattr(obj, 'row_type') and isinstance(encoded, dict)
                and encoded.get('source_path') and 'source_item' not in encoded):
            encoded['source_item'] = profile_relative_path(
                encoded['source_path'], encoded.get('profile'))
        return encoded

    def encode_object(self, obj):
        # json calls default() for every value it cannot serialise, not only for
        # record objects, and it has no set type. ccl's CachedMetadata carries one
        # in `_declarations`, which used to reach the object fallback below and take
        # the entire file down with it. Sorted so two runs stay comparable.
        if isinstance(obj, (set, frozenset)):
            return sorted(obj, key=str)

        if isinstance(obj, WebBrowser.URLItem):
            item = HindsightEncoder.base_encoder(obj)

            # A visit whose time could not be read gets base_encoder's 1970 placeholder.
            item['timestamp_desc'] = (
                'Last Visited Time' if getattr(obj, 'timestamp', None) else 'Not a time')
            item['data_type'] = 'chrome:history:page_visited'
            if obj.browser_family != 'Safari':  # Safari doesn't record whether a URL is hidden
                item['url_hidden'] = 'true' if item.get('hidden') else 'false'

            # .get() throughout: base_encoder drops keys whose value is None, so a page
            # the browser recorded without a title would raise KeyError here -- and that
            # escapes write_jsonl_record and aborts the whole file, losing every
            # remaining record rather than the one.
            item['message'] = f"{item.get('url')} ({item.get('title')}) " \
                              f"[count: {item.get('visit_count')}]"

            # base_encoder drops keys whose value is None, so these are only present on
            # a browser that recorded them; deleting them unconditionally would raise on
            # one that didn't.
            for key in ('name', 'row_type', 'visit_time', 'last_visit_time', 'hidden'):
                item.pop(key, None)
            return item

        if isinstance(obj, Chrome.MediaItem):
            item = HindsightEncoder.base_encoder(obj)

            item['timestamp_desc'] = 'Media Playback End'
            item['data_type'] = 'chrome:history:media_playback'
            item['message'] = media_message(obj)

            return item

        if isinstance(obj, Chrome.SessionItem):
            item = HindsightEncoder.base_encoder(obj)
            item['source_long'] = 'Chrome Sessions'

            row_type = item.get('row_type', '')
            if 'closed' in row_type and 'navigation' not in row_type:
                item['timestamp_desc'] = 'Close Time'
                item['data_type'] = f'chrome:session:{row_type.split("(")[1].rstrip(")").replace(" ", "_")}'
                item['message'] = f'{row_type}: {item.get("value", "")}'
            elif 'last active' in row_type:
                item['timestamp_desc'] = 'Last Active Time'
                item['data_type'] = 'chrome:session:tab_last_active'
                item['message'] = f'{row_type}: {item.get("value", "")}'
            else:
                item['timestamp_desc'] = 'Navigation Time'
                item['data_type'] = 'chrome:session:navigation'
                item['message'] = f"{item.get('url', '')} ({item.get('title', '')})"
            if getattr(obj, 'timestamp', None) is None:
                # base_encoder dates these to the epoch.
                item['timestamp_desc'] = 'Not a time'

            # Serialize page_state as structured JSON for JSONL output
            if item.get('page_state') and item.get('page_state').top_frame:
                ps = item.get('page_state')
                tf = ps.top_frame
                ps_dict = {'version': ps.version}

                if ps.referenced_files:
                    ps_dict['referenced_files'] = ps.referenced_files

                frame_dict = {}
                if tf.url:
                    frame_dict['url'] = tf.url
                if tf.referrer:
                    frame_dict['referrer'] = tf.referrer
                if tf.state_object:
                    frame_dict['state_object'] = tf.state_object
                if tf.scroll_offset_x or tf.scroll_offset_y:
                    frame_dict['scroll_offset'] = {'x': tf.scroll_offset_x, 'y': tf.scroll_offset_y}
                if tf.page_scale_factor and tf.page_scale_factor != 1.0:
                    frame_dict['page_scale_factor'] = tf.page_scale_factor
                if tf.initiator_origin:
                    frame_dict['initiator_origin'] = tf.initiator_origin
                if tf.form_elements:
                    frame_dict['form_elements'] = [
                        {'name': fe.name, 'type': fe.type, 'values': fe.values}
                        for fe in tf.form_elements
                    ]
                if tf.http_body:
                    body_dict = {
                        'contains_passwords': tf.http_body.contains_passwords,
                        'http_content_type': tf.http_body.http_content_type,
                    }
                    elements = []
                    for el in tf.http_body.elements:
                        if el.element_type == 0 and el.data:
                            elements.append({'type': 'data', 'data': el.data.decode('utf-8', errors='replace')})
                        elif el.element_type == 1:
                            elements.append({'type': 'file', 'path': el.file_path,
                                             'offset': el.file_offset, 'length': el.file_length})
                        elif el.element_type == 2:
                            elements.append({'type': 'blob', 'uuid': el.blob_uuid})
                    if elements:
                        body_dict['elements'] = elements
                    frame_dict['http_body'] = body_dict
                if tf.children:
                    frame_dict['children'] = [
                        {'url': c.url, 'referrer': c.referrer, 'initiator_origin': c.initiator_origin}
                        for c in tf.children if c.url
                    ]

                ps_dict['top_frame'] = frame_dict
                item['page_state'] = ps_dict
            elif 'page_state' in item:
                item.pop('page_state', None)

            for _key in ('row_type', 'name'):
                item.pop(_key, None)
            return item

        if isinstance(obj, WebBrowser.DownloadItem):
            item = HindsightEncoder.base_encoder(obj)

            item['timestamp_desc'] = 'Last Access Time' \
                if '(opened)' in (getattr(obj, 'row_type', '') or '') else 'File Downloaded'
            item['data_type'] = 'chrome:history:file_downloaded'

            item['message'] = f"{item.get('url')} " \
                              f"({item.get('full_path') or item.get('target_path')})"
            # Firefox's places.sqlite has no byte counts, and base_encoder drops None,
            # so this is only appended when the browser actually recorded them.
            if item.get('received_bytes') is not None or item.get('total_bytes') is not None:
                item['message'] += (f". Received {item.get('received_bytes')}"
                                    f"/{item.get('total_bytes')} bytes")

            for key in ('row_type', 'start_time'):
                item.pop(key, None)
            return item

        if isinstance(obj, Chrome.BrowserExtension):
            item = HindsightEncoder.base_encoder(obj)

            item['timestamp_desc'] = 'Not a time'
            item['data_type'] = 'chrome:extension:installed'
            item['source_long'] = 'Chrome Extensions'
            item['url'] = item.get('ext_id')

            item['message'] = f'{item.get("name", "")} ({item.get("version", "")})'

            # Firefox leaves the script and permission fields out of the record. Say
            # that they were not read, so their absence is not taken for "none".
            if obj.not_parsed:
                item['not_parsed'] = list(obj.not_parsed)

            return item

        if isinstance(obj, Chrome.CookieItem):
            item = HindsightEncoder.base_encoder(obj)

            item['data_type'] = 'chrome:cookie:entry'
            item['source_long'] = 'Chrome Cookies'
            if item.get('row_type') == 'cookie (accessed)':
                item['timestamp_desc'] = 'Last Access Time'
            elif item.get('row_type') == 'cookie (created)':
                item['timestamp_desc'] = 'Creation Time'
            item['host'] = item.get('host_key')
            item['cookie_name'] = item.get('name')
            item['data'] = item.get('value') if item.get('value') != '<encrypted>' else ''
            # `or ''` rather than just .get(): a cookie row with no host would make
            # .get() return None and .lstrip() raise, which is the same whole-file
            # failure as the KeyError, just with a different name.
            item['url'] = (item.get('url') or '').lstrip('.')
            item['url'] = f'https://{item["url"]}' if item.get('secure') else f'http://{item["url"]}'
            if item.get('expires_utc') == '1970-01-01T00:00:00+00:00':
                item.pop('expires_utc', None)
            # Convert these from 1/0 to true/false to match Plaso
            item['secure'] = 'true' if item.get('secure') else 'false'
            item['httponly'] = 'true' if item.get('httponly') else 'false'
            item['persistent'] = 'true' if item.get('persistent') else 'false'

            item['message'] = (f'{item["url"]} ({item["cookie_name"]}) Flags: [HTTP only] = {item["httponly"]} '
                               f'[Persistent] = {item["persistent"]}')

            for _key in ('creation_utc', 'last_access_utc', 'row_type', 'host_key', 'name', 'value'):
                item.pop(_key, None)
            return item

        if isinstance(obj, Chrome.AutofillItem):
            item = HindsightEncoder.base_encoder(obj)

            item['timestamp_desc'] = 'Used Time'
            item['data_type'] = 'chrome:autofill:entry'
            item['source_long'] = 'Chrome Autofill'
            item['usage_count'] = item.get('count')
            item['field_name'] = item.get('name')

            item['message'] = f'{item["field_name"]}: {item.get("value")} '                               f'(times used: {item["usage_count"]})'

            for key in ('name', 'row_type', 'count', 'date_created'):
                item.pop(key, None)
            return item

        if isinstance(obj, Chrome.OmniboxPredictionItem):
            item = HindsightEncoder.base_encoder(obj)

            # The table records no time; base_encoder dates the row to the epoch.
            item['timestamp_desc'] = 'Not a time'
            item['data_type'] = 'chrome:omnibox:prediction'
            item['source_long'] = 'Chrome Network Action Predictor'
            # A NULL text or URL is left out rather than shown as "", which reads as a
            # recorded empty value; an empty string Chrome stored is still quoted.
            user_text, url = item.get('user_text'), item.get('url')
            item['message'] = (f'Omnibox text "{user_text}"' if user_text is not None
                               else 'Omnibox prediction')
            if url is not None:
                item['message'] += f' -> {url}'
            if item.get('value'):
                item['message'] += f' ({item["value"]})'

            for key in ('name', 'value', 'row_type'):
                item.pop(key, None)
            return item

        if isinstance(obj, Chrome.TopSiteItem):
            item = HindsightEncoder.base_encoder(obj)

            # Only the v3 schema records a time; base_encoder dates the others to the epoch.
            item['timestamp_desc'] = ('Not a time' if obj.timestamp is None else
                                      'Last Updated' if item.get('last_forced') is None else 'Thumbnail Requested')
            item['data_type'] = 'chrome:ntp:top_site'
            item['source_long'] = 'Chrome Top Sites'
            item['message'] = HindsightEncoder.tile_message(
                'Page Chrome wanted a thumbnail of' if item.get('forced') else 'Most visited site', item)

            for key in ('name', 'value', 'row_type', 'last_updated', 'last_forced'):
                item.pop(key, None)
            return item

        if isinstance(obj, Chrome.FaviconPageItem):
            item = HindsightEncoder.base_encoder(obj)

            # The time is the icon's, not a visit's; base_encoder dates a row with none to
            # the epoch.
            item['timestamp_desc'] = {
                'icon last_updated': 'Favicon Last Updated',
                'icon last_requested': 'Favicon Last Requested'}.get(item.get('time_source'), 'Not a time')
            item['data_type'] = 'chrome:favicon:page'
            item['source_long'] = 'Chrome Favicons'
            item['message'] = f'Icon stored for {item.get("url")} [{item.get("value")}]'

            for key in ('value', 'row_type', 'time_source'):
                item.pop(key, None)
            return item

        if isinstance(obj, Chrome.NtpCustomLinkItem):
            item = HindsightEncoder.base_encoder(obj)

            # Preferences records no time; base_encoder dates the row to the epoch.
            item['timestamp_desc'] = 'Not a time'
            item['data_type'] = 'chrome:ntp:custom_link'
            item['source_long'] = 'Chrome New Tab Page custom links'
            item['message'] = HindsightEncoder.tile_message('New Tab Page shortcut', item)

            for key in ('name', 'value', 'row_type'):
                item.pop(key, None)
            return item

        if isinstance(obj, Chrome.BookmarkItem):
            item = HindsightEncoder.base_encoder(obj)

            item['timestamp_desc'] = 'Creation Time'
            item['data_type'] = 'chrome:bookmark:entry'
            item['source_long'] = 'Chrome Bookmarks'

            item['message'] = f'{item.get("name")} ({item.get("url")}) bookmarked in folder "{item.get("parent_folder")}"'

            for _key in ('value', 'row_type', 'date_added'):
                item.pop(_key, None)
            return item

        if isinstance(obj, Chrome.BookmarkFolderItem):
            item = HindsightEncoder.base_encoder(obj)

            item['timestamp_desc'] = 'Creation Time'
            item['data_type'] = 'chrome:bookmark:folder'
            item['source_long'] = 'Chrome Bookmarks'

            item['message'] = f'"{item.get("name")}" bookmark folder created in folder "{item.get("parent_folder")}"'

            for _key in ('value', 'row_type', 'date_added'):
                item.pop(_key, None)
            return item

        if isinstance(obj, Chrome.LocalStorageItem):
            item = HindsightEncoder.base_encoder(obj)

            item['timestamp_desc'] = 'Not a time'
            item['data_type'] = 'chrome:local_storage:entry'
            item['source_long'] = 'Chrome LocalStorage'
            # The origin as stored. It used to be sliced from its second character, for a
            # leading "_" that no reader here leaves on, so every url lost its first letter.
            item['url'] = item.get('origin')
            item['state_friendly'] = item.get('state')
            item['state'] = 0 if item.get('state') == 'Deleted' else 1

            item['message'] = f'key: {item.get("key")} value: {item.get("value")}'

            item.pop('row_type', None)
            return item

        if isinstance(obj, Chrome.SessionStorageItem):
            item = HindsightEncoder.base_encoder(obj)

            item['timestamp_desc'] = 'Not a time'
            item['data_type'] = 'chrome:session_storage:entry'
            item['source_long'] = 'Chrome Session Storage'
            item['url'] = item.get('origin')
            item['state_friendly'] = item.get('state')
            item['state'] = 0 if item.get('state') == 'Deleted' else 1

            item['message'] = f'key: {item.get("key", "")} value: {item.get("value", "")}'

            item.pop('row_type', None)
            return item

        if isinstance(obj, Chrome.IndexedDBItem):
            item = HindsightEncoder.base_encoder(obj)

            # value is a property, so base_encoder's __dict__ walk never sees it, and the
            # private fields it does see must not reach the output: _value_obj is an
            # arbitrary deserialized structure json cannot be relied on to render. Same
            # pattern as the cache body a few branches up.
            item.pop('_value_obj', None)
            item.pop('_value_str', None)
            item['value'] = obj.value

            item['timestamp_desc'] = 'Not a time'
            item['data_type'] = 'chrome:indexeddb:entry'
            item['source_long'] = 'Chrome IndexedDB'
            item['url'] = item.get('origin')
            item['state_friendly'] = item.get('state')
            item['state'] = 0 if item.get('state') == 'Deleted' else 1

            item['message'] = (
                f'database: {item.get("database", "")} '
                f'object store: {item.get("object_store", "")} '
                f'key: {item.get("key", "")} '
                f'value: {item.get("value", "")}'
            )

            item.pop('row_type', None)
            return item

        if isinstance(obj, Chrome.FileSystemItem):
            item = HindsightEncoder.base_encoder(obj)

            item['timestamp_desc'] = 'Not a time'
            item['data_type'] = 'chrome:file_system:entry'
            item['source_long'] = 'Chrome File System'
            item['url'] = item.get('origin')
            item['state_friendly'] = item.get('state')
            item['state'] = 0 if item.get('state') == 'Deleted' else 1

            item['message'] = f'key: {item.get("key")} value: {item.get("value")}'

            item.pop('row_type', None)
            return item

        if isinstance(obj, Chrome.LoginItem):
            item = HindsightEncoder.base_encoder(obj)

            item['timestamp_desc'] = 'Used Time'
            item['data_type'] = 'chrome:login_item:entry'
            item['source_long'] = 'Chrome Logins'
            item['usage_count'] = item.get('count')

            item['message'] = f'{item.get("name")}: {item.get("value")} used on '                               f'{item.get("url")} (total times used: {item["usage_count"]})'

            for key in ('row_type', 'count', 'date_created'):
                item.pop(key, None)
            return item

        if isinstance(obj, Chrome.OmniboxShortcutItem):
            item = HindsightEncoder.base_encoder(obj)

            # With no last_access_time the datetime is base_encoder's epoch placeholder.
            item['timestamp_desc'] = 'Last Access Time' if obj.timestamp else 'Not a time'
            item['data_type'] = 'chrome:omnibox:shortcut'
            item['source_long'] = 'Chrome Omnibox Shortcuts'
            # A NULL field is left out rather than shown as "" or None; an empty string
            # Chrome stored is still quoted.
            text, chosen = item.get('text'), item.get('fill_into_edit')
            if chosen is None:
                chosen = item.get('url')
            # A REAL a damaged or edited database left in any column can be infinite or
            # NaN, which strict JSON has no number for; it is written as text, as utils does.
            for key, value in item.items():
                if isinstance(value, float) and not math.isfinite(value):
                    item[key] = 'NaN' if math.isnan(value) else (
                        'Infinity' if value > 0 else '-Infinity')
            hits = item.get('number_of_hits')
            item['message'] = f'Omnibox text "{text}"' if text is not None else 'Omnibox shortcut'
            if chosen is not None:
                item['message'] += f' -> "{chosen}"'
            if hits is not None:
                item['message'] += f' (times chosen: {hits})'

            for key in ('name', 'value', 'row_type'):
                item.pop(key, None)
            return item

        if isinstance(obj, Chrome.PreferenceItem):
            item = HindsightEncoder.base_encoder(obj)

            item['timestamp_desc'] = 'Update Time'
            item['data_type'] = 'chrome:preferences:entry'
            item['source_long'] = 'Chrome Preferences'
            item['message'] = f'Updated preference: {item.get("key")}: {item.get("value")}'

            # The times of an extension are kept in its settings, but say what it did.
            row_type = item.get('row_type') or ''
            if row_type.startswith('extension ('):
                event = row_type[len('extension ('):-1]
                item['timestamp_desc'] = {
                    'installed': 'Installation Time', 'installed or updated': 'Installation or Update Time',
                }.get(event, 'Update Time')
                item['message'] = f'Extension {event}: {item.get("key")}: {item.get("value")}'

            for _key in ('row_type', 'name'):
                item.pop(_key, None)
            return item

        if isinstance(obj, Chrome.ExtensionStorageItem):
            item = HindsightEncoder.base_encoder(obj)

            item['timestamp_desc'] = 'Not a time'
            item['data_type'] = 'chrome:extension_storage:entry'
            item['source_long'] = 'Chrome Extension Storage'
            item['url'] = item.get('extension_id')
            item['state_friendly'] = item.get('state')
            item['state'] = 0 if item.get('state') == 'Deleted' else 1

            item['message'] = (
                f'extension: {item.get("extension_name", "")} '
                f'key: {item.get("key", "")} '
                f'value: {item.get("value", "")}'
            )

            item.pop('row_type', None)
            return item

        if isinstance(obj, Chrome.SyncDataItem):
            item = HindsightEncoder.base_encoder(obj)

            item['timestamp_desc'] = 'Not a time'
            item['data_type'] = 'chrome:sync_data:entry'
            item['source_long'] = 'Chrome Sync Data'
            item['state_friendly'] = item.get('state')
            item['state'] = 0 if item.get('state') == 'Deleted' else 1

            item['message'] = f'key: {item.get("key", "")} value: {item.get("value", "")}'

            item.pop('row_type', None)
            return item

        if isinstance(obj, Chrome.SiteSetting):
            item = HindsightEncoder.base_encoder(obj)

            # base_encoder dates a setting with no recorded time to the epoch.
            if item.get('key') == 'Status: Deleted' or obj.timestamp is None:
                item['timestamp_desc'] = 'Not a time'
            else:
                item['timestamp_desc'] = 'Update Time'

            item['data_type'] = 'chrome:site_setting:entry'
            item['source_long'] = 'Chrome Site Settings'

            # Topics rows are site settings in the other outputs, but nothing was set.
            topics = {'site setting (browsing topics)': ('usage', 'Last Used Time'),
                      'site setting (browsing topics epoch)': ('topic', 'Calculation Time')}.get(obj.row_type)
            if topics:
                item['data_type'] = f'chrome:browsing_topics:{topics[0]}'
                item['source_long'] = 'Chrome Browsing Topics'
                if obj.timestamp is not None:
                    item['timestamp_desc'] = topics[1]

            if item.get('key') == 'Status: Deleted':
                item['message'] = 'Updated site setting (recovered deleted record)'
            elif topics:
                page = f' on {item["url"]}' if item.get('url') else ''
                item['message'] = f'{item.get("key")}{page}: {item.get("value")}'
            else:
                item['message'] = f'Updated site setting: {item.get("key")}: {item.get("value")}'

            for _key in ('row_type', 'name'):
                item.pop(_key, None)
            return item

        if isinstance(obj, WebBrowser.ServiceWorkerItem):
            item = HindsightEncoder.base_encoder(obj)
            item['source_long'] = 'Chrome Service Workers'
            item['data_type'] = 'chrome:service_worker:registration'
            HindsightEncoder.promote_timestamp(
                item, 'last_modified', 'Registration Last Modified')
            item['message'] = (f"{item.get('scope_url', '')} "
                               f"(script: {item.get('script_url', '')})")
            item.pop('row_type', None)
            return item

        if isinstance(obj, WebBrowser.ServiceWorkerResourceItem):
            item = HindsightEncoder.base_encoder(obj)
            item['source_long'] = 'Chrome Service Workers'
            item['data_type'] = 'chrome:service_worker:resource'
            item['timestamp_desc'] = 'Not a time'
            # A purgeable resource is one the browser has orphaned from its
            # registration, so the state is worth stating; and ~1% have no origin at
            # all, which is why it is appended rather than embedded.
            message = f"resource {item.get('resource_id', '')}"
            if item.get('resource_state'):
                message += f" ({item.get('resource_state')})"
            if item.get('origin'):
                message += f" for {item.get('origin')}"
            item['message'] = message
            item.pop('row_type', None)
            return item

        if isinstance(obj, WebBrowser.ServiceWorkerScriptItem):
            item = HindsightEncoder.base_encoder(obj)
            item['source_long'] = 'Chrome Service Workers'
            item['data_type'] = 'chrome:service_worker:script'
            HindsightEncoder.promote_timestamp(
                item, 'response_time', 'Script Response Time')
            item['message'] = (f"{item.get('url', '')} "
                               f"({item.get('content_type', '')}, "
                               f"{item.get('body_size', '')} bytes)")
            item.pop('row_type', None)
            return item

        if isinstance(obj, WebBrowser.ServiceWorkerCacheStorageItem):
            item = HindsightEncoder.base_encoder(obj)
            item['source_long'] = 'Chrome Service Workers'
            item['data_type'] = 'chrome:service_worker:cache_entry'
            HindsightEncoder.promote_timestamp(item, 'entry_time', 'Cache Entry Time')
            item['message'] = (f"{item.get('request_url', '')} "
                               f"(cache: {item.get('cache_name', '')})")
            item.pop('row_type', None)
            return item

        if isinstance(obj, WebBrowser.ServiceWorkerUserDataItem):
            item = HindsightEncoder.base_encoder(obj)
            item['source_long'] = 'Chrome Service Workers'
            item['data_type'] = 'chrome:service_worker:user_data'
            item['timestamp_desc'] = 'Not a time'
            item['message'] = (f"{item.get('user_data_key', '')} "
                               f"for {item.get('scope_url', '') or item.get('origin', '')}")
            item.pop('row_type', None)
            return item

        if isinstance(obj, WebBrowser.CacheItem):
            item = HindsightEncoder.base_encoder(obj)

            # A cache entry whose source recorded no fetch time gets the epoch that
            # base_encoder substitutes (Timesketch requires a datetime on every event).
            # Calling that "Last Visit Time" would assert a 1970 visit that never
            # happened, so it is labelled the same way as the other timeless records.
            item['timestamp_desc'] = \
                'Last Visit Time' if obj.timestamp is not None else 'Not a time'
            item['data_type'] = 'chrome:cache:entry'
            item['source_long'] = 'Chrome Cache'
            item['original_url'] = item.get('url')
            item['cache_type'] = item.get('row_type')

            if 'recovered' in (item['cache_type'] or ''):
                # Deleted from the cache, whether or not its body could still be read.
                item['cached_state'] = 'Recovered'
            elif item.get('data_summary') == '<no data>':
                item['cached_state'] = 'Evicted'
            else:
                item['cached_state'] = 'Cached'

            item['message'] = f'Original URL: {item["original_url"]}'

            item.pop('row_type', None)
            return item

        # Not a record at all: a foreign object sitting in a record's field. Records
        # are the things that carry a row_type; every Hindsight item base sets one
        # and no ccl class does.
        if not hasattr(obj, 'row_type'):
            return HindsightEncoder.value_encoder(obj)

        # No branch matched. Emitting the record generically beats dropping it: a
        # dropped record is absent from the output while the run still counts it, so the
        # report is short by an amount nothing states. This is how Service Worker data
        # and Firefox history went missing from JSONL for as long as they did.
        item = HindsightEncoder.base_encoder(obj)
        row_type = item.get('row_type') or type(obj).__name__
        item['data_type'] = 'hindsight:' + re.sub(
            r'[^a-z0-9]+', '_', str(row_type).lower()).strip('_')
        item.setdefault('timestamp_desc', 'Not a time')
        item.setdefault('message', str(item.get('value', '')))
        item.pop('row_type', None)
        HindsightEncoder.warn_unhandled(type(obj).__name__, item['data_type'])
        return item


class AnalysisSession(object):
    def __init__(
            self, input_path=None, profile_paths=None, cache_path=None, browser_type=None, available_input_types=None,
            version=None, display_version=None, output_name=None, log_path=None, no_copy=None, temp_dir=None,
            timezone=None, available_output_formats=None, selected_output_format=None, available_decrypts=None,
            selected_decrypts=None, parsed_artifacts=None, artifacts_display=None, artifacts_counts=None,
            parsed_storage=None, parsed_sync_data=None, plugin_descriptions=None, selected_plugins=None, plugin_results=None,
            hindsight_version=None, preferences=None, originator_guids=None, artifact_filter=None):
        self.input_path = input_path
        self.profile_paths = profile_paths
        self.cache_path = cache_path
        self.browser_type = browser_type
        self.available_input_types = available_input_types
        self.version = version
        self.display_version = display_version
        self.output_name = output_name
        self.log_path = log_path
        self.no_copy = no_copy
        self.temp_dir = temp_dir
        self.timezone = timezone
        self.available_output_formats = available_output_formats
        self.selected_output_format = selected_output_format
        self.available_decrypts = available_decrypts
        self.selected_decrypts = selected_decrypts
        self.parsed_artifacts = parsed_artifacts
        # {profile_path: {artifact key: ArtifactResult}} -- the authoritative record of
        # what every profile produced. Counts are summed across profiles for display,
        # but an outcome ("the Cookies DB failed") is only meaningful attached to the
        # profile it happened in, so the per-profile shape is what gets stored.
        self.artifact_results = {}
        # Which artifacts this run is allowed to parse. A permissive filter by default,
        # so nothing changes for callers that don't set one. The same object is shared
        # by every profile's browser object, so its record of what was skipped covers
        # the whole run.
        self.artifact_filter = artifact_filter or ArtifactFilter()
        # --progress: "auto", "live", "plain" or "none". "auto" is the live table on a
        # terminal and plain lines otherwise; see webbrowser.resolve_progress_mode.
        self.progress_mode = 'auto'
        self.parsed_storage = parsed_storage
        self.parsed_extension_data = []
        self.parsed_sync_data = parsed_sync_data
        self.originator_guids = originator_guids
        self.plugin_descriptions = plugin_descriptions
        self.selected_plugins = selected_plugins
        self.plugin_results = plugin_results
        self.hindsight_version = hindsight_version
        self.preferences = preferences
        self.fatal_error = None
        # {profile_path: detected family}; populated by find_browser_profiles().
        self.detected_profile_families = {}
        # Linked folders find_browser_profiles() did not search, as they lead out of the input.
        self.unsearched_links = 0
        # True when the search found no profile and fell back to treating the
        # input path as one; set by find_browser_profiles().
        self.used_input_path_as_profile = False

        if self.version is None:
            self.version = []
        # (browser name, its versions, its display version, whether those are browser
        # versions) for each parsed profile; generate_display_version() groups them.
        self.detected_versions = []

        if self.available_input_types is None:
            self.available_input_types = ['Chrome', 'Firefox', 'Safari']

        if self.parsed_artifacts is None:
            self.parsed_artifacts = []

        if self.parsed_storage is None:
            self.parsed_storage = []

        if self.parsed_sync_data is None:
            self.parsed_sync_data = []

        if self.originator_guids is None:
            self.originator_guids = {}

        if self.available_output_formats is None:
            self.available_output_formats = ['sqlite', 'jsonl']

        if self.available_decrypts is None:
            self.available_decrypts = {'windows': 0, 'mac': 0, 'linux': 0}

        if self.plugin_results is None:
            self.plugin_results = {}

        if self.preferences is None:
            self.preferences = []

        if __version__:
            self.hindsight_version = __version__

        # Load API keys from config file
        self.api_keys = self.load_api_keys()
        # Knowledge Graph entity IDs the Chrome profiles sent to Google, and how many
        # came back with a name; see describe_kg_lookup.
        self.kg_ids_sent = 0
        self.kg_ids_resolved = 0

        # Try to import modules for different output formats, adding to self.available_output_format array if successful
        try:
            import xlsxwriter
            self.available_output_formats.append('xlsx')
        except ImportError:
            log.warning("Couldn't import module 'xlsxwriter'; XLSX output disabled.")

        # Set output name to default if not set by user
        if self.output_name is None:
            self.output_name = f'Hindsight Report ({time.strftime("%Y-%m-%dT%H-%M-%S")})'

        # Try to import modules for cookie decryption on different OSes.
        # Windows
        try:
            import win32crypt
            self.available_decrypts['windows'] = 1
        except ImportError:
            self.available_decrypts['windows'] = 0

        # Mac OS
        try:
            import keyring
            self.available_decrypts['mac'] = 1
        except ImportError:
            self.available_decrypts['mac'] = 0

        # Linux / Mac OS
        try:
            import Cryptodome.Cipher.AES
            import Cryptodome.Protocol.KDF
            self.available_decrypts['linux'] = 1
        except ImportError:
            self.available_decrypts['linux'] = 0
            self.available_decrypts['mac'] = 0

    @staticmethod
    def load_api_keys():
        """Load API keys from hindsight_config.json.

        Searches the current working directory and the project root for a config file.
        Returns a dict of key names to values (e.g. {'kg_api_key': 'ABC123'}).
        """
        config_locations = [
            os.path.join(os.getcwd(), 'hindsight_config.json'),
            os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'hindsight_config.json'),
        ]
        for config_path in config_locations:
            if os.path.isfile(config_path):
                try:
                    with open(config_path, 'r') as f:
                        config = json.load(f)
                    log.info(f'Loaded config from {config_path}')
                    return config
                except (json.JSONDecodeError, OSError) as e:
                    log.warning(f'Error reading config file {config_path}: {e}')
        return {}

    def record_profile_results(self, profile_path, browser_analysis):
        """Store one profile's artifact records, keyed by the profile they came from.

        Replaces the old three-dict merge. Counts used to be summed into a single
        session dict as each profile finished, which threw away which profile a number
        came from -- and, when an artifact failed in one profile but parsed in another,
        threw away the failure entirely.
        """
        results = getattr(browser_analysis, 'artifact_results', None)
        if not results:
            return
        self.artifact_results.setdefault(profile_path, {}).update(results)
        # Nothing is logged here: log_unparsed_summary() reports the same artifacts at
        # the end of the run, better formatted and without repeating the profile path on
        # every line. This used to log them too, immediately above that summary.

    @property
    def artifacts_counts(self):
        """{artifact key: total records across all profiles}.

        Derived, so it cannot drift from `artifact_results`. Artifacts that produced no
        count (failed or skipped) are absent rather than zero.
        """
        totals = {}
        for results in self.artifact_results.values():
            for key, result in results.items():
                if result.count is not None:
                    totals[key] = totals.get(key, 0) + result.count
        return totals

    @property
    def artifacts_display(self):
        """{artifact key: human-readable label}, merged across profiles."""
        labels = {}
        for results in self.artifact_results.values():
            for key, result in results.items():
                if result.label is not None:
                    labels[key] = result.label
        return labels

    @property
    def artifacts_status(self):
        """{profile_path: {artifact key: status}} for artifacts that aren't a clean count."""
        return {
            profile: {k: r.status for k, r in results.items() if r.status is not None}
            for profile, results in self.artifact_results.items()
            if any(r.status is not None for r in results.values())
        }

    def artifact_status_descriptions(self):
        """{artifact key: one-line status} for every artifact that isn't a clean count.

        Built for output that shows one row per artifact; a partial parse describes
        what was lost rather than just saying "partial".
        """
        described = {}
        for key in self.artifact_status_summary():
            description = self.describe_artifact_status(key)
            if description:
                described[key] = description
        return described

    def log_unparsed_summary(self):
        """Write a consolidated "what was not parsed" block at the end of the run.

        The per-artifact lines are correct but scattered through hundreds of lines of
        progress output. This gathers them in one place, per profile, with the reason
        attached, so "what is missing from this report, and why" has a single answer.

        Formatted like the rest of the log -- a heading, then ` - ` items and `   - `
        sub-items -- rather than as a banner, so it reads as part of the run.
        """
        anything = False
        for profile_path, results in sorted(self.artifact_results.items()):
            notable = [r for r in results.values() if r.status or r.is_partial]
            if not notable:
                continue
            if not anything:
                log.info('Not Parsed items (summary)')
                anything = True
            log.info(f' - Profile: {profile_path}')
            for result in sorted(notable, key=lambda r: (r.status or '', r.key)):
                label = result.label or result.key
                if result.status == ARTIFACT_STATUS_SKIPPED:
                    log.info(f'   - {label}: not parsed; excluded by --only/--skip')
                elif result.status == ARTIFACT_STATUS_FAILED:
                    reason = result.detail or 'reason not recorded'
                    log.info(f'   - {label}: not parsed; {reason}')
                elif result.is_partial:
                    log.info(f'   - {label}: parsed {result.count}, '
                             f'{result.describe_unparsed()}; each unparsed source is '
                             f'logged above as "Unparsed source in {result.key}", and '
                             f'each unparsed record as "Unparsed record in {result.key}" '
                             f'at the debug level (--log-level debug)')
        if anything:
            sources, records, artifacts = self.unparsed_totals()
            if sources or records:
                log.info(f' - Totals: {sources} source(s) and {records} record(s) '
                         f'unparsed across {artifacts} artifact(s)')
                if sources:
                    log.info('   - An unparsed source is a whole store or file that '
                             'could not be opened; how much it held is unknown, so '
                             'counts for that artifact are a floor, not a total')

    def unparsed_totals(self):
        """(sources, records, artifacts) not read across the whole run.

        Sources and records are counted separately because they answer different
        questions: unparsed records are a bounded loss within a source that *was*
        enumerated, while an unparsed source could have held any number of records, so
        it caps what the run's totals can be used to claim.
        """
        sources = records = artifacts = 0
        for results in self.artifact_results.values():
            for result in results.values():
                if result.is_partial:
                    artifacts += 1
                    sources += result.unparsed_sources
                    records += result.unparsed_records
        return sources, records, artifacts

    def describe_kg_lookup(self):
        """One line for the end-of-run summary if the run sent IDs to Google, or None.

        With a kg_api_key configured the lookup runs on its own, so the summary says
        that the run went online, and with what, rather than leaving it to the log.
        """
        if not self.kg_ids_sent:
            return None
        return (f'Sent {self.kg_ids_sent} entity ID(s) to Google (kgsearch.googleapis.com); '
                f'{self.kg_ids_resolved} resolved')

    def describe_unparsed_totals(self):
        """One line for the end-of-run summary, or None if nothing was lost."""
        sources, records, artifacts = self.unparsed_totals()
        if not (sources or records):
            return None
        parts = []
        if sources:
            parts.append(f'{sources} source{"s" if sources != 1 else ""}')
        if records:
            parts.append(f'{records} record{"s" if records != 1 else ""}')
        # The caller labels this row "Unparsed"; repeating the word here just pads it.
        return (f'{", ".join(parts)} across '
                f'{artifacts} artifact{"s" if artifacts != 1 else ""}')

    def artifact_status_summary(self):
        """Flatten per-profile statuses to {count_key: {status: [profile, ...]}}.

        For output that presents one combined view of a multi-profile run. Per-profile
        detail stays in `self.artifacts_status`; this only makes the combined view able
        to say "failed", and in how many profiles, instead of showing a bare count.
        """
        summary = {}
        for profile_path, statuses in self.artifacts_status.items():
            for count_key, status in statuses.items():
                summary.setdefault(count_key, {}).setdefault(status, []).append(profile_path)
        return summary

    def describe_artifact_status(self, count_key):
        """One-line status for `count_key` across the run, or None if it has none.

        Names the profile count when only some profiles were affected, because a
        partial failure reads very differently from a total one.
        """
        statuses = self.artifact_status_summary().get(count_key)
        if not statuses:
            return None
        # For a partial parse, the useful answer is what was lost, not the word
        # "partial"; the counts are summed across the profiles that reported them.
        if set(statuses) == {'partial'}:
            sources = sum(r.unparsed_sources for results in self.artifact_results.values()
                          for k, r in results.items() if k == count_key)
            records = sum(r.unparsed_records for results in self.artifact_results.values()
                          for k, r in results.items() if k == count_key)
            parts = []
            if sources:
                parts.append(f'{sources} source{"s" if sources != 1 else ""}')
            if records:
                parts.append(f'{records} record{"s" if records != 1 else ""}')
            return f'{", ".join(parts)} unparsed'
        total_profiles = len(self.profile_paths or []) or 1
        parts = []
        for status, profiles in sorted(statuses.items()):
            if total_profiles > 1:
                parts.append(f'{status} in {len(profiles)} of {total_profiles} profiles')
            else:
                parts.append(status)
        return '; '.join(parts)

    def promote_object_to_analysis_session(self, item_name, item_value):
        if self.__dict__.get(item_name):
            self.__dict__[item_name]['data'].extend(item_value['data'])
            # TODO: add some checks around value of presentation. It *shouldn't* differ...
            self.__dict__[item_name]['presentation'] = item_value['presentation']

        else:
            setattr(self, item_name, item_value)

    # Variants a profile can be detected/dispatched as. `is_profile()` detects the
    # engine family ('Chrome' for Chromium, 'Firefox', 'Safari');
    # `detect_browser_variant()` then refines that into a specific variant below. Chromium variants share the
    # Chrome parser and Tor shares the Firefox parser — they differ only in
    # variant, not in which files are present or how they're parsed.
    FIREFOX_VARIANTS = {'Firefox', 'Tor'}
    SAFARI_VARIANTS = {'Safari'}

    # A unique top-level key in a Chromium profile's `Preferences` JSON identifies
    # the variant. Plain Chrome/Chromium has none of these.
    CHROMIUM_VARIANT_PREFS_KEYS = (
        ('edge', 'Edge'),
        ('brave', 'Brave'),
        ('vivaldi', 'Vivaldi'),
    )

    # Substrings in a Firefox profile's `prefs.js` that mark a Tor Browser profile.
    TOR_PREFS_MARKERS = ('torbrowser.', 'extensions.torbutton', 'extensions.torlauncher')

    # `-b/--browser_type` override values (case-insensitive) -> variant. Chromium
    # itself maps to 'Chrome' since the two are indistinguishable in this dataset.
    BROWSER_TYPE_ALIASES = {
        'chrome': 'Chrome',
        'chromium': 'Chrome',
        'edge': 'Edge',
        'brave': 'Brave',
        'vivaldi': 'Vivaldi',
        'firefox': 'Firefox',
        'tor': 'Tor',
        'safari': 'Safari',
    }

    # The history file that marks a profile, and its engine family.
    PROFILE_MARKERS = (('History', 'Chrome'), ('places.sqlite', 'Firefox'), ('History.db', 'Safari'))

    @classmethod
    def _has_readable_history(cls, base_path, names, evidence_roots):
        """Whether one of `names` is a history database that would be opened: a file, with
        neither it nor a sidecar a link out of `evidence_roots` (see utils.open_sqlite_db)."""
        return any(os.path.isfile(os.path.join(base_path, name)) and not any(
            outside_link(os.path.join(base_path, name + suffix), evidence_roots)
            for suffix in SQLITE_SIDECAR_SUFFIXES) for name in names)

    @classmethod
    def is_profile(cls, base_path, existing_files, evidence_roots=None):
        """Return the detected browser engine family for `base_path`, or None.

        A Chromium profile (Chrome/Edge/Brave/...) has a ``History`` SQLite file;
        a Firefox profile (Firefox/Tor) has ``places.sqlite``; a Safari folder has
        ``History.db``. Returns the engine family name ('Chrome', 'Firefox' or
        'Safari') so callers can dispatch per profile, or None if no marker is present.
        Variant (Chrome vs Edge vs Brave, or Firefox vs Tor) is a separate refinement — see ``detect_browser_variant``.
        The return value is truthy for a recognized profile and falsy otherwise,
        so existing boolean callers keep working.
        """
        markers = [(name, family) for name, family in cls.PROFILE_MARKERS if name in existing_files]
        for name, family in markers:
            if cls._has_readable_history(base_path, [name], evidence_roots or [base_path]):
                return family
        # A link out of `evidence_roots` (by default, the profile), or to a file that isn't on
        # this computer, still marks a profile, so that the run reports the history it
        # couldn't read; but only where no other history can be read.
        for name, family in markers:
            marker = os.path.join(base_path, name)
            if os.path.isfile(marker) or os.path.islink(marker) and not os.path.exists(marker):
                return family

        return None

    @classmethod
    def detect_browser_variant(cls, base_path, existing_files, family, evidence_roots=None):
        """Refine an engine `family` from `is_profile()` into a specific variant.

        Chromium variants are told apart by a unique top-level key in the
        profile's ``Preferences`` JSON (e.g. Edge -> ``edge``, Brave -> ``brave``);
        Tor is told apart from Firefox by Tor-specific keys in ``prefs.js``. These
        files sit alongside the history marker and travel with a copied profile,
        so detection works even when the original directory path is gone. Falls
        back to the plain variant ('Chrome'/'Firefox') when no marker is found —
        plain Chromium has no distinguishing key, so it stays 'Chrome'.

        A file that is a link out of `evidence_roots` (by default, the profile) isn't read.
        """
        existing_files = [
            name for name in ('Preferences', 'prefs.js') if name in existing_files
            and not outside_link(os.path.join(base_path, name), evidence_roots or [base_path])]
        if family == 'Chrome':
            if 'Preferences' in existing_files:
                prefs = cls._load_json(os.path.join(base_path, 'Preferences'))
                if isinstance(prefs, dict):
                    for key, variant in cls.CHROMIUM_VARIANT_PREFS_KEYS:
                        if key in prefs:
                            return variant
            return 'Chrome'

        if family == 'Firefox':
            if 'prefs.js' in existing_files:
                try:
                    with open(os.path.join(base_path, 'prefs.js'), encoding='utf-8', errors='replace') as f:
                        prefs_text = f.read()
                    if any(marker in prefs_text for marker in cls.TOR_PREFS_MARKERS):
                        return 'Tor'
                except OSError as e:
                    log.warning(f'Unable to read prefs.js in {base_path}; Exception: {e}')
            return 'Firefox'

        return family

    @staticmethod
    def _load_json(path):
        """Load a JSON file, returning None on any read/parse error."""
        try:
            with open(path, encoding='utf-8') as f:
                return json.load(f)
        except (OSError, ValueError) as e:
            log.warning(f'Unable to read JSON file {path}; Exception: {e}')
            return None

    def _resolve_pipeline(self, variant):
        """Map a variant to the parser pipeline that should process it.

        Chromium variants (Chrome/Edge/Brave/Vivaldi) use the Chrome parser;
        Firefox/Tor use the Firefox parser; Safari has its own.

        Brave used to be special-cased here: Muon-era Brave (pre-2018) stored history
        in ``session-store-*`` JSON rather than a SQLite ``History``, and had its own
        parser. That parser was removed -- it had been raising ``TypeError`` on
        construction for some time, so the path was dead rather than merely unused, and
        no such profile is detected as a profile anyway (``is_profile`` requires
        ``History``, ``places.sqlite`` or ``History.db``). Modern Brave is Chromium and
        parses via Chrome like any other variant.
        """
        if variant in self.FIREFOX_VARIANTS:
            return 'firefox'
        if variant in self.SAFARI_VARIANTS:
            return 'safari'
        return 'chrome'

    def _evidence_roots(self, input_path):
        """The folders files may be read from. A link to elsewhere in them is followed, such as
        from a profile to a cache kept beside it; see utils.outside_link."""
        return [path for path in (input_path, normalize_profile_path(self.cache_path)) if path]

    def search_subdirs(self, base_path, evidence_root=None):
        """Recursively search a path for browser profiles.

        Links to directories aren't followed. One that stays inside the input leads to a
        directory this search reaches anyway, or back to one above it; one that leaves it
        leads to this computer's own files, and is logged.
        """
        evidence_root = evidence_root or base_path
        found_profile_paths = []

        try:
            base_dir_listing = os.listdir(base_path)
        except Exception as e:
            log.warning(f'Unable to read directory; Exception: {e}')
            return found_profile_paths

        evidence_roots = self._evidence_roots(evidence_root)
        family = self.is_profile(base_path, base_dir_listing, evidence_roots)
        if family:
            found_profile_paths.append(base_path)
            self.detected_profile_families[base_path] = \
                self.detect_browser_variant(base_path, base_dir_listing, family, evidence_roots)
        for item in base_dir_listing:
            item_path = os.path.join(base_path, item)
            if is_link(item_path):
                outside = os.path.isdir(item_path) and outside_link(item_path, [evidence_root])
                if outside:
                    log.info(f' - Not searched for profiles: {describe_outside_link(*outside)}')
                    self.unsearched_links += 1
            elif os.path.isdir(item_path):
                profile_found_in_subdir = self.search_subdirs(item_path, evidence_root)
                if profile_found_in_subdir:
                    found_profile_paths.extend(profile_found_in_subdir)
        return found_profile_paths

    def find_browser_profiles(self, base_path, warn=True):
        """Search a path for browser profiles, detecting each profile's browser family.

        Records the detected family (Chrome/Firefox/Safari) per profile path in
        ``self.detected_profile_families`` so ``run()`` can dispatch the right
        pipeline per profile when no ``-b`` override is given.

        Set ``warn=False`` to suppress the "no profiles found" warning; callers
        that run the search a second time (the early profile count in
        ``hindsight.py``) use it so the warning is logged once, not twice.

        When nothing is found the input path itself is returned as a last-resort
        profile, and ``self.used_input_path_as_profile`` is set so callers can
        tell that fallback apart from a real single-profile result.

        Every path returned is normalized (see ``utils.normalize_profile_path``).
        Each profile path becomes the ``profile`` value on all of that profile's
        records, so it is normalized here, once, before anything is keyed on it.
        """
        # Before the detection map is filled: it is keyed by these paths, and run()
        # looks profiles up in it by the paths returned here.
        base_path = normalize_profile_path(base_path)
        # Reset detection state so a re-run (and the early count in hindsight.py)
        # don't accumulate stale entries.
        self.detected_profile_families = {}
        self.used_input_path_as_profile = False
        self.unsearched_links = 0
        found_profile_paths = []
        base_dir_listing = os.listdir(base_path)

        # A recognized history file (Chrome 'History', Firefox 'places.sqlite' or
        # Safari 'History.db') is the minimum required for useful analysis. Its
        # absence here says nothing yet: an app-data root is not itself a profile,
        # and the profiles under it are found by the search below.
        evidence_roots = self._evidence_roots(base_path)
        family = self.is_profile(base_path, base_dir_listing, evidence_roots)
        if family and family != 'Safari' and self._has_readable_history(
                base_path, [name for name, _ in self.PROFILE_MARKERS], evidence_roots):
            found_profile_paths.append(base_path)
            self.detected_profile_families[base_path] = \
                self.detect_browser_variant(base_path, base_dir_listing, family, evidence_roots)

        else:
            # Only search sub dirs if the current dir is not a Profile (Profiles are not
            # nested). Safari is the exception: from Safari 17, a Safari folder can hold
            # each extra profile's History.db in Profiles/<UUID>. A history file that can't
            # be read, as it is a link out of the input, doesn't end the search either.
            found_profile_paths.extend(self.search_subdirs(base_path))

        if self.unsearched_links and warn:
            # One line, as an image of a whole system can hold hundreds of them.
            log.warning(f'{self.unsearched_links} linked folder(s) under {base_path} lead outside it '
                        f'and were not searched for profiles; each is named above')

        # If we did not find any valid Profiles, attempt to process the input
        # path as a Profile
        if not found_profile_paths:
            if warn:
                log.warning(
                    f"No browser profiles found under {base_path}; no Chrome 'History', "
                    f"Firefox 'places.sqlite' or Safari 'History.db' file is present there or "
                    f"in any subdirectory. Processing the input path as a Profile; analysis may not "
                    f"be very useful.")
            self.used_input_path_as_profile = True
            found_profile_paths = [base_path]

        log.debug("Profile paths: " + str(found_profile_paths))
        return found_profile_paths

    def generate_display_version(self):
        """Name each browser in the run with its versions: 'Chrome 63-65; Safari History.db schema v15'.

        Browser versions of one browser merge into a range. A schema version (Safari's
        History.db) is a different number, so it keeps its own label and never joins a
        range.
        """
        self.version = sorted(self.version)
        groups = {}
        for name, versions, display, is_browser_version in self.detected_versions:
            group = groups.setdefault(name or 'Unknown browser', {'numbers': [], 'labels': []})
            if is_browser_version:
                group['numbers'].extend(versions)
            elif display and display not in group['labels']:
                group['labels'].append(display)

        parts = []
        for name, group in groups.items():
            texts = []
            if group['numbers']:
                low, high = min(group['numbers']), max(group['numbers'])
                texts.append(f'{low}-{high}' if low != high else f'{low}')
            texts.extend(str(label) for label in group['labels'])
            parts.append(f'{name} {", ".join(texts)}' if texts else f'{name} version unknown')
        self.display_version = '; '.join(parts) if parts else 'None'

    # Lists folded from each browser analysis into the session, by attribute name.
    # parsed_extension_data and parsed_sync_data are Chrome-only for now; a browser
    # that doesn't have one is skipped.
    BROWSER_COLLECTIONS = (
        'parsed_artifacts',
        'parsed_storage',
        'parsed_extension_data',
        'parsed_sync_data',
        'preferences',
    )

    def absorb_browser_analysis(self, profile_path, browser_analysis):
        """Fold one finished browser analysis into this session.

        Collections are folded by attribute name rather than by branching on the
        browser, so a collection one browser doesn't produce is simply skipped.

        installed_extensions carries no 'presentation' (the nested Extensions
        worksheet renders it), so it is promoted explicitly here rather than by the
        loop at the end of this method.
        """
        for name in self.BROWSER_COLLECTIONS:
            values = getattr(browser_analysis, name, None)
            if values:
                getattr(self, name).extend(values)

        self.record_profile_results(profile_path, browser_analysis)
        # The session's `version` holds browser versions only; a schema version is kept
        # with its browser's name in detected_versions instead.
        versions = list(getattr(browser_analysis, 'version', None) or [])
        is_browser_version = getattr(browser_analysis, 'version_is_browser_version', True)
        if is_browser_version:
            self.version.extend(versions)
        self.detected_versions.append((
            getattr(browser_analysis, 'browser_name', None), versions,
            getattr(browser_analysis, 'display_version', None), is_browser_version))
        self.kg_ids_sent += getattr(browser_analysis, 'kg_ids_sent', 0)
        self.kg_ids_resolved += getattr(browser_analysis, 'kg_ids_resolved', 0)

        # hasattr, not a truthiness test: an empty structure is still recorded for the
        # profile it belongs to.
        if hasattr(browser_analysis, 'session_structure'):
            if not hasattr(self, 'session_structures'):
                self.session_structures = []
            self.session_structures.append({
                'profile': profile_path,
                **browser_analysis.session_structure
            })
        # Each of an older Chrome's session files is a session of its own.
        for structure in getattr(browser_analysis, 'profile_session_structures', ()):
            if not hasattr(self, 'session_structures'):
                self.session_structures = []
            self.session_structures.append({'profile': profile_path, **structure})

        browser_extensions = getattr(browser_analysis, 'installed_extensions', None)
        if browser_extensions and browser_extensions.get('data'):
            if not getattr(self, 'installed_extensions', None):
                self.installed_extensions = {'data': []}
            self.installed_extensions.setdefault('data', [])
            self.installed_extensions['data'].extend(browser_extensions['data'])

        for item, value in browser_analysis.__dict__.items():
            if isinstance(value, dict):
                try:
                    # A {'presentation': ..., 'data': ...} attribute is a renderable
                    # block; promote it so the session carries it into the report.
                    if value.get('presentation') and value.get('data'):
                        self.promote_object_to_analysis_session(item, value)
                except Exception as e:
                    log.info(f'Exception occurred while analyzing {item} for analysis session promotion: {e}')

    def run(self):
        # Recorded in the output (the SQLite run_metadata table), so a file says when
        # it was made and what it read. The input path is normalized now, against the
        # working directory this run reads it from: done at export, a relative path
        # would resolve against wherever the process is by then.
        self.run_started = datetime.datetime.now(datetime.UTC)
        self.run_input_path = normalize_profile_path(self.input_path) if self.input_path else None

        if self.selected_output_format is None:
            self.selected_output_format = self.available_output_formats[-1]

        # If the timezone exists as a string, convert it to a tzinfo object
        if self.timezone is not None and isinstance(self.timezone, str):
            timezone = parse_timezone(self.timezone)
            if timezone is None:
                log.warning("Couldn't understand timezone; using UTC.")
                timezone = datetime.timezone.utc
            self.timezone = timezone
        elif self.timezone is None:
            self.timezone = datetime.timezone.utc

        # Redact secret values before dumping the options. Log files are routinely
        # attached to bug reports, so the key names are kept (useful for confirming
        # which config was picked up) but the values never reach disk.
        loggable_options = dict(self.__dict__)
        if loggable_options.get('api_keys'):
            loggable_options['api_keys'] = {
                key_name: '<redacted>' for key_name in loggable_options['api_keys']}
        # INFO rather than DEBUG: this is the run's own record of what it was asked to
        # do, so it belongs in a default-level log.
        log.info("Options: " + str(loggable_options))

        # A separate cache directory (-c) is spelled the way profile paths are (see
        # find_browser_profiles); otherwise records from it carry the path as typed,
        # with / and \ mixed once os.path.join extends it. Kept in a local rather
        # than written back, so self.cache_path stays as configured: a run refused
        # below, then retried, normalizes the configured path afresh.
        cache_path = normalize_profile_path(self.cache_path)

        # Normalize the optional -b/--browser_type override. When set, it forces a
        # single family for every discovered profile (case-insensitive); when unset,
        # each profile's family is auto-detected by find_browser_profiles().
        if self.browser_type:
            normalized = self.BROWSER_TYPE_ALIASES.get(str(self.browser_type).strip().lower())
            if not normalized:
                self.fatal_error = (
                    f"Unrecognized browser type '{self.browser_type}'. "
                    f"Valid values: {', '.join(sorted(set(self.BROWSER_TYPE_ALIASES.values())))}.")
                log.error(self.fatal_error)
                return False
            self.browser_type = normalized

        # Analysis start time
        log.info("Starting analysis")
        # A Hindsight older than the profile it reads can't place that profile's Chrome
        # version, so say where this copy's knowledge stops.
        newest_chrome = max(chromium_schema_versions.RELEASE_TAGS)
        log.info(f'Chrome version data goes up to Chrome {newest_chrome} (generated '
                 f'{chromium_schema_versions.GENERATED}); a profile from a newer Chrome is '
                 f'reported as {newest_chrome} at most.')
        log.info(f'Firefox version data goes up to Firefox {max(firefox_schema_versions.RELEASE_TAGS)} '
                 f'(generated {firefox_schema_versions.GENERATED}).')
        if self.artifact_filter.is_active:
            log.info(f'Artifact selection in effect -- {self.artifact_filter.describe()}')

        log.info(f'Reading files from {self.input_path}')
        try:
            input_listing = os.listdir(self.input_path)
        except OSError as e:
            fail_message = f'Unable to read input directory; {e}'
            log.error(fail_message)
            self.fatal_error = fail_message
            return False
        log.info("Input directory contents: " + str(input_listing))

        # Search input directory for browser profiles to analyze
        input_profiles = self.find_browser_profiles(self.input_path)
        log.info(f' - Found {len(input_profiles)} browser profile(s): {input_profiles}')
        self.profile_paths = input_profiles

        # Make sure the input is what we're expecting
        assert isinstance(self.profile_paths, list)
        assert len(self.profile_paths) >= 1

        # Files are only read from what the examiner pointed at.
        evidence_roots = self._evidence_roots(self.run_input_path)

        for found_profile_path in self.profile_paths:

            # An explicit -b override wins; otherwise use the per-profile detected
            # family, defaulting to Chrome (covers the "process input path as a
            # Profile" fallback, where no marker was found).
            profile_browser_type = (
                self.browser_type
                or self.detected_profile_families.get(found_profile_path)
                or "Chrome")
            pipeline = self._resolve_pipeline(profile_browser_type)
            log.info(f' - Parsing profile {found_profile_path} as {profile_browser_type}')

            if pipeline == "chrome":
                browser_analysis = Chrome(found_profile_path, browser_name=profile_browser_type,
                                          available_decrypts=self.available_decrypts,
                                          cache_path=cache_path, timezone=self.timezone,
                                          no_copy=self.no_copy, temp_dir=self.temp_dir,
                                          originator_guids=self.originator_guids,
                                          artifact_filter=self.artifact_filter)
                browser_analysis.progress_mode = resolve_progress_mode(self.progress_mode)
                browser_analysis.evidence_roots = evidence_roots
                browser_analysis.process(api_keys=self.api_keys)
                self.absorb_browser_analysis(found_profile_path, browser_analysis)

            elif pipeline == "firefox":
                browser_analysis = Firefox(found_profile_path, browser_name=profile_browser_type,
                                           cache_path=cache_path,
                                           timezone=self.timezone,
                                           no_copy=self.no_copy, temp_dir=self.temp_dir,
                                           artifact_filter=self.artifact_filter)
                browser_analysis.progress_mode = resolve_progress_mode(self.progress_mode)
                browser_analysis.evidence_roots = evidence_roots
                browser_analysis.process()
                self.absorb_browser_analysis(found_profile_path, browser_analysis)

            elif pipeline == "safari":
                if cache_path:
                    log.warning(f' - Cache path {cache_path} is not used for Safari; '
                                f'Hindsight does not parse its cache')
                browser_analysis = Safari(found_profile_path, browser_name=profile_browser_type,
                                          timezone=self.timezone,
                                          no_copy=self.no_copy, temp_dir=self.temp_dir,
                                          artifact_filter=self.artifact_filter)
                browser_analysis.progress_mode = resolve_progress_mode(self.progress_mode)
                browser_analysis.evidence_roots = evidence_roots
                browser_analysis.process()
                self.absorb_browser_analysis(found_profile_path, browser_analysis)

        self.apply_originator_visit_sources()
        self.apply_etag_analysis()
        self.generate_display_version()
        self.log_unparsed_summary()
        return True

    def apply_etag_analysis(self):
        """Decode the ETag on each download and cache record.

        Most servers build an ETag from the file's modification time and size, so it
        can say when the file was last changed on the server and how big it was. Each
        decode is checked against the Last-Modified header and the byte count stored
        with the same response; see pyhindsight/lib/etag.py for the formats.
        """
        decoded_count = 0
        for item in self.parsed_artifacts:
            if not getattr(item, 'etag', None):
                continue

            content_encoding = encoded_size = encoded_md5 = None
            if isinstance(item, WebBrowser.DownloadItem):
                size = item.total_bytes
                reference_time = item.start_time
                reference_label = 'the download'
                size_label = 'total bytes'
                body = None
            else:
                # body_sha256 is only set when the cached bytes are the resource itself
                # rather than a still-encoded copy, which is also the condition for
                # their length and hash to be comparable with the ETag's.
                body = getattr(item, 'data', None) if getattr(item, 'body_sha256', None) else None
                size = len(body) if body else None
                reference_time = item.timestamp
                reference_label = 'the request'
                size_label = 'the cached body size'
                # A server sending a precompressed file builds its ETag from that file,
                # so the decoded size can match the compressed Content-Length instead.
                metadata = getattr(item, 'metadata', None)
                content_range = None
                if metadata is not None:
                    try:
                        content_range = (metadata.get_attribute('content-range') or [None])[0]
                    except (AttributeError, TypeError):
                        pass
                if content_range:
                    # A range response (206) holds only part of the file, so its length
                    # and hash say nothing about the ETag. The total after the slash,
                    # when the server gave one rather than '*', is the file's size.
                    body = None
                    size_label = 'the Content-Range total'
                    try:
                        size = int(content_range.rpartition('/')[2])
                    except (TypeError, ValueError):
                        size = None
                elif body and metadata is not None:
                    try:
                        content_encoding = (metadata.get_attribute('content-encoding') or [None])[0]
                        encoded_size = int((metadata.get_attribute('content-length') or [0])[0])
                    except (AttributeError, TypeError, ValueError):
                        pass
                    encoded_md5 = getattr(item, 'encoded_md5', None)
            if not isinstance(reference_time, datetime.datetime) or reference_time.year < 1971:
                reference_time = None

            try:
                result = etag.analyze(
                    item.etag, last_modified=item.last_modified, size=size,
                    reference_time=reference_time, reference_label=reference_label,
                    size_label=size_label, body=body, timezone=self.timezone,
                    content_encoding=content_encoding, encoded_size=encoded_size,
                    encoded_md5=encoded_md5)
            except Exception as e:
                log.warning(f'Could not analyze ETag {item.etag!r}: {e}')
                continue
            if result is None:
                continue

            item.etag_format = result.format
            item.etag_modified = result.modified.astimezone(self.timezone) if result.modified else None
            item.etag_size = result.size
            item.etag_notes = result.summary or None
            if result.modified is not None or result.size is not None:
                decoded_count += 1

        if decoded_count:
            log.info(f' - Decoded a server-side modification time or size from {decoded_count} ETags')

    def apply_originator_visit_sources(self):
        if not self.originator_guids:
            return

        updated_count = 0
        for item in self.parsed_artifacts:
            if not isinstance(item, Chrome.URLItem):
                continue

            cache_guid = getattr(item, 'originator_cache_guid', None)
            if not cache_guid:
                continue

            cache_entry = self.originator_guids.get(cache_guid)
            if not cache_entry:
                continue

            if item.visit_source not in (None, 'Synced', 0):
                continue

            device_parts = []
            hostname = cache_entry.get('hostname')
            os_type = cache_entry.get('os_type')
            model = cache_entry.get('model')
            if os_type:
                device_parts.append(os_type)
            if model:
                device_parts.append(model)

            device_suffix = f" ({', '.join(device_parts)})" if device_parts else ""
            if hostname:
                item.visit_source = f'Synced from "{hostname}"{device_suffix}'
            else:
                item.visit_source = f"Synced{device_suffix}"
            updated_count += 1

        if updated_count:
            log.info(f' - Applied originator cache info to {updated_count} URL visit sources')

    def run_plugins(self):
        # Each plugin that is tried gets a row in plugin_results, which is what the
        # report lists: one that failed to load as "import failed", one that failed
        # when run as "failed".
        log.info("Selected plugins: " + str(self.selected_plugins))
        completed_plugins = []
        console = rich.console.Console()
        mode = resolve_progress_mode(self.progress_mode)

        if mode != 'none':
            console.rule("Running Plugins", style="green")
            console.print()

        custom_plugins = pyhindsight.plugins.find_custom_plugins()

        with PluginDisplay(mode, console) as display:
            for plugin in self.selected_plugins:

                # First check built-in plugins that ship with Hindsight
                for standard_plugin in pyhindsight.plugins.__all__:
                    # Check if the standard plugin is the selected_plugin we're looking for
                    if standard_plugin == plugin:
                        # Check to see if we've already run this plugin (likely from a different path)
                        if plugin in completed_plugins:
                            log.info(f" - Skipping '{plugin}'; a plugin with that name has run already")
                            continue

                        log.info(f" - Loading '{plugin}' [standard plugin]")
                        try:
                            module = importlib.import_module(f"pyhindsight.plugins.{plugin}")
                        except ImportError as e:
                            log.error(f" - Error: {e}")
                            display.finished(plugin, "unknown", "import failed", failed=True)
                            self.plugin_results[plugin] = [plugin, "unknown", "import failed"]
                            continue
                        except Exception as e:
                            log.error(f" - Exception in {plugin} plugin: {e}")
                            display.finished(plugin, "unknown", "import failed", failed=True)
                            self.plugin_results[plugin] = [plugin, "unknown", "import failed"]
                            continue
                        friendly_name, version = pyhindsight.plugins.plugin_identity(module, plugin)
                        try:
                            log.info(f" - Running '{friendly_name}' plugin")
                            display.started(friendly_name, version)
                            parsed_items = module.plugin(self)
                            display.finished(friendly_name, version, parsed_items)
                            self.plugin_results[plugin] = [friendly_name, version, parsed_items]
                            log.info(f" - Completed; {parsed_items}")
                            completed_plugins.append(plugin)
                            break
                        except Exception as e:
                            display.finished(friendly_name, version, "failed", failed=True)
                            self.plugin_results[plugin] = [friendly_name, version, 'failed']
                            log.info(f" - Failed; {e}")

                # Then the custom plugins. pyhindsight.plugins.custom_plugin_dirs() says
                # where they are looked for.
                for custom_plugin, plugin_dir in custom_plugins:
                    if custom_plugin != plugin:
                        continue
                    if plugin in completed_plugins:
                        log.info(f" - Skipping '{plugin}'; a plugin with that name has run already")
                        continue

                    # The full path, so the log shows which file ran.
                    log.info(f" - Loading '{plugin}' [custom plugin] from "
                             f"{os.path.join(plugin_dir, plugin + '.py')}")
                    try:
                        module = pyhindsight.plugins.load_custom_plugin(plugin, plugin_dir)
                    except ImportError as e:
                        log.error(f" - Error: {e}")
                        display.finished(plugin, "unknown", "import failed", failed=True)
                        self.plugin_results[plugin] = [plugin, "unknown", "import failed"]
                        continue
                    except Exception as e:
                        log.error(f" - Exception in {plugin} plugin: {e}")
                        display.finished(plugin, "unknown", "import failed", failed=True)
                        self.plugin_results[plugin] = [plugin, "unknown", "import failed"]
                        continue
                    friendly_name, version = pyhindsight.plugins.plugin_identity(module, plugin)
                    try:
                        log.info(f" - Running '{friendly_name}' plugin")
                        display.started(friendly_name, version)
                        parsed_items = module.plugin(self)
                        display.finished(friendly_name, version, parsed_items)
                        self.plugin_results[plugin] = [friendly_name, version, parsed_items]
                        log.info(f" - Completed; {parsed_items}")
                        completed_plugins.append(plugin)
                    except Exception as e:
                        display.finished(friendly_name, version, "failed", failed=True)
                        self.plugin_results[plugin] = [friendly_name, version, 'failed']
                        log.info(f" - Failed; {e}")

    def generate_excel(self, output_object):
        # strings_to_formulas is off because write() otherwise turns any string starting
        # with "=" into a formula, and these strings come from the evidence: a site can
        # put one in a header, cookie or storage value. Nothing here writes a formula.
        workbook = xlsxwriter.Workbook(
            output_object,
            {'in_memory': True, 'strings_to_urls': False, 'strings_to_formulas': False})
        # Applies to every add_worksheet() call below (xlsxwriter falls back to this
        # attribute when no explicit worksheet_class is passed), so a None in any column
        # blanks that cell instead of silently dropping the rest of the row.
        workbook.worksheet_class = NoneSafeWorksheet

        # Track used sheet names to avoid duplicates
        used_sheet_names = set()

        def get_unique_sheet_name(base_name):
            """Return a unique sheet name, appending a number if needed."""
            # Excel sheet names are limited to 31 characters
            base_name = base_name[:31]
            name = base_name
            counter = 2
            while name.lower() in used_sheet_names:
                suffix = f" ({counter})"
                # Make room for the suffix within the 31 char limit
                name = base_name[:31 - len(suffix)] + suffix
                counter += 1
            used_sheet_names.add(name.lower())
            return name

        w = RolloverWorksheet(workbook, 'Timeline', get_unique_sheet_name)
        used_sheet_names.add('timeline')

        # Define cell formats
        title_header_format = workbook.add_format({'font_color': 'white', 'bg_color': 'gray', 'bold': 'true'})
        center_header_format = workbook.add_format(
            {'font_color': 'black', 'align': 'center', 'bg_color': 'gray', 'bold': 'true'})
        header_format = workbook.add_format({'font_color': 'black', 'bg_color': 'gray', 'bold': 'true'})
        black_type_format = workbook.add_format({'font_color': 'black', 'align': 'left'})
        black_date_format = workbook.add_format({'font_color': 'black', 'num_format': 'yyyy-mm-dd hh:mm:ss.000'})
        black_url_format = workbook.add_format({'font_color': 'black', 'align': 'left'})
        black_field_format = workbook.add_format({'font_color': 'black', 'align': 'left'})
        black_value_format = workbook.add_format({'font_color': 'black', 'align': 'left', 'num_format': '0'})
        black_flag_format = workbook.add_format({'font_color': 'black', 'align': 'center'})
        black_trans_format = workbook.add_format({'font_color': 'black', 'align': 'left'})
        gray_type_format = workbook.add_format({'font_color': 'gray', 'align': 'left'})
        gray_date_format = workbook.add_format({'font_color': 'gray', 'num_format': 'yyyy-mm-dd hh:mm:ss.000'})
        gray_url_format = workbook.add_format({'font_color': 'gray', 'align': 'left'})
        gray_field_format = workbook.add_format({'font_color': 'gray', 'align': 'left'})
        gray_value_format = workbook.add_format({'font_color': 'gray', 'align': 'left', 'num_format': '0'})
        gray_wrap_format = workbook.add_format({'font_color': 'gray', 'align': 'left', 'text_wrap': True})
        red_type_format = workbook.add_format({'font_color': 'red', 'align': 'left'})
        red_date_format = workbook.add_format({'font_color': 'red', 'num_format': 'yyyy-mm-dd hh:mm:ss.000'})
        red_url_format = workbook.add_format({'font_color': 'red', 'align': 'left'})
        red_field_format = workbook.add_format({'font_color': 'red', 'align': 'right'})
        red_value_format = workbook.add_format({'font_color': 'red', 'align': 'left', 'num_format': '0'})
        green_type_format = workbook.add_format({'font_color': 'green', 'align': 'left'})
        green_date_format = workbook.add_format({'font_color': 'green', 'num_format': 'yyyy-mm-dd hh:mm:ss.000'})
        green_url_format = workbook.add_format({'font_color': 'green', 'align': 'left'})
        green_field_format = workbook.add_format({'font_color': 'green', 'align': 'left'})
        green_value_format = workbook.add_format({'font_color': 'green', 'align': 'left'})
        blue_type_format = workbook.add_format({'font_color': 'blue', 'align': 'left'})
        blue_date_format = workbook.add_format({'font_color': 'blue', 'num_format': 'yyyy-mm-dd hh:mm:ss.000'})
        blue_url_format = workbook.add_format({'font_color': 'blue', 'align': 'left'})
        blue_field_format = workbook.add_format({'font_color': 'blue', 'align': 'left'})
        blue_value_format = workbook.add_format({'font_color': 'blue', 'align': 'left'})

        ################################
        # Timeline worksheet
        ################################

        # Title bar
        w.merge_range('A1:I1', f'Hindsight Internet History Forensics (v{__version__}) - Timeline', title_header_format)
        w.merge_range('J1:W1', 'URL Visit Specific', center_header_format)
        w.merge_range('X1:AC1', 'Download Specific', center_header_format)
        w.merge_range('AD1:AF1', 'Download & Cache Specific', center_header_format)
        w.merge_range('AG1:AH1', 'Cache Specific', center_header_format)
        w.write(0, 34, 'Sync', center_header_format)

        # Write column headers
        w.write(1, 0, 'Type', header_format)
        w.write(1, 1, f'Timestamp ({self.timezone})', header_format)
        w.write(1, 2, 'URL', header_format)
        w.write(1, 3, 'Title / Name / Status', header_format)
        w.write(1, 4, 'Data / Value / Path', header_format)
        w.write(1, 5, 'Interpretation', header_format)
        w.write(1, 6, 'Profile', header_format)
        w.write(1, 7, 'Source Item', header_format)
        w.write(1, 8, 'Visit Source', header_format)
        w.write(1, 9, 'Visit ID', header_format)
        w.write(1, 10, 'From Visit', header_format)
        w.write(1, 11, 'Opener Visit', header_format)
        w.write(1, 12, 'Visit Duration', header_format)
        w.write(1, 13, 'Visit Count', header_format)
        w.write(1, 14, 'Typed Count', header_format)
        w.write(1, 15, 'URL Hidden', header_format)
        w.write(1, 16, 'Transition', header_format)
        w.write(1, 17, 'Categories', header_format)
        w.write(1, 18, 'Entities', header_format)
        w.write(1, 19, 'Cluster', header_format)
        w.write(1, 20, 'Window ID', header_format)
        w.write(1, 21, 'Tab ID', header_format)
        w.write(1, 22, 'Response Code', header_format)
        w.write(1, 23, 'Interrupt Reason', header_format)
        w.write(1, 24, 'Danger Type', header_format)
        w.write(1, 25, 'Opened?', header_format)
        w.write(1, 26, 'MIME Type', header_format)
        w.write(1, 27, 'Referrer', header_format)
        w.write(1, 28, 'Tab URL', header_format)
        w.write(1, 29, 'ETag', header_format)
        w.write(1, 30, 'Last Modified', header_format)
        w.write(1, 31, f'ETag Decoded ({self.timezone})', header_format)
        w.write(1, 32, 'All HTTP Headers', header_format)
        w.write(1, 33, 'Body SHA256', header_format)
        w.write(1, 34, 'Sync State', header_format)

        # Set column widths
        w.set_column('A:A', 16)  # Type
        w.set_column('B:B', 21)  # Date
        w.set_column('C:C', 60)  # URL
        w.set_column('D:D', 25)  # Title / Name / Status
        w.set_column('E:E', 60)  # Data / Value / Path
        w.set_column('F:F', 40)  # Interpretation
        w.set_column('G:G', 20)  # Profile
        w.set_column('H:H', 20)  # Source Item
        w.set_column('I:I', 14)  # Visit Source

        # URL Visit Specific
        w.set_column('M:M', 14)  # Visit Duration
        w.set_column('N:P', 6)   # Visit Count, Typed Count, Hidden
        w.set_column('Q:Q', 12)  # Transition
        w.set_column('R:R', 18)  # Categories
        w.set_column('S:S', 18)  # Entities
        w.set_column('T:T', 15)  # Cluster
        w.set_column('U:U', 12)  # Window ID
        w.set_column('V:V', 12)  # Tab ID
        w.set_column('W:W', 12)  # Response Code

        # Download Specific
        w.set_column('X:X', 12)  # Interrupt Reason
        w.set_column('Y:Y', 24)  # Danger Type
        w.set_column('Z:Z', 12)  # Opened
        w.set_column('AA:AA', 25)  # MIME Type
        w.set_column('AB:AB', 40)  # Referrer
        w.set_column('AC:AC', 40)  # Tab URL

        # Common between Downloads and Cache
        w.set_column('AD:AD', 12)  # ETag
        w.set_column('AE:AE', 27)  # Last Modified
        w.set_column('AF:AF', 70)  # ETag Decoded

        # Cache Specific
        w.set_column('AG:AG', 30)  # HTTP Headers
        w.set_column('AH:AH', 66)  # Body SHA256 (64 hex characters)

        # Sync
        w.set_column('AI:AI', 16)  # Sync State

        def write_etag_analysis(row, item, value_format):
            # One readable cell here; SQLite and JSONL keep the parts as separate fields
            # for querying. Set by apply_etag_analysis, so absent on items that never
            # went through a run. An unrecognized ETag says nothing beyond the ETag
            # column beside it, so its cell is left empty here.
            etag_format = getattr(item, 'etag_format', None)
            if not etag_format or etag_format == 'Unrecognized':
                return
            parts = [etag_format]
            if getattr(item, 'etag_modified', None) is not None:
                parts.append(f'modified {friendly_date(item.etag_modified)}')
            if getattr(item, 'etag_size', None) is not None:
                parts.append(f'{item.etag_size:,} bytes')
            if getattr(item, 'etag_notes', None):
                parts.append(item.etag_notes)
            w.write(row, 31, ' | '.join(parts), value_format)

        # Start at the row after the headers and begin writing out the items in parsed_artifacts
        row_number = 2
        seen_session_form_data = set()  # dedup key: (url, name, type, value)
        for item in sorted(self.parsed_artifacts, key=timeline_sort_key):
            try:
                # Firefox's 'url (from favicons)' rows are URLItems and take the next branch.
                if isinstance(item, Chrome.FaviconPageItem):
                    w.write_string(row_number, 0, item.row_type, black_type_format)  # record_type
                    w.write(row_number, 1, friendly_date(item.timestamp), black_date_format)  # date (the icon's)
                    w.write_string(row_number, 2, item.url, black_url_format)  # page URL
                    w.write_string(row_number, 4, item.value, black_value_format)  # labeled fields
                    w.write(row_number, 5, item.interpretation, black_value_format)  # Interpretation
                    w.write(row_number, 6, item.profile, black_type_format)  # Profile
                    w.write(row_number, 7, item.source_item, black_type_format)  # Source Item

                elif item.row_type.startswith("url"):
                    w.write_string(row_number, 0, item.row_type, black_type_format)  # record_type
                    w.write(row_number, 1, friendly_date(item.timestamp), black_date_format)  # date
                    w.write_string(row_number, 2, item.url, black_url_format)  # URL
                    w.write_string(row_number, 3, item.name, black_field_format)  # Title
                    w.write(row_number, 4, item.value or "", black_value_format)  # Data / Value / Path
                    w.write(row_number, 5, item.interpretation, black_value_format)  # Interpretation
                    w.write(row_number, 6, item.profile, black_type_format)  # Profile
                    w.write(row_number, 7, item.source_item or '', black_type_format)  # Source Item
                    w.write(row_number, 8, item.visit_source, black_type_format)  # Visit Source
                    w.write(row_number, 9, item.visit_id, black_flag_format)
                    w.write(row_number, 10, item.from_visit, black_flag_format)
                    w.write(row_number, 11, item.opener_visit, black_flag_format)
                    w.write(row_number, 12, item.visit_duration, black_flag_format)
                    w.write(row_number, 13, item.visit_count, black_flag_format)
                    w.write(row_number, 14, item.typed_count, black_flag_format)
                    w.write(row_number, 15, item.hidden, black_flag_format)
                    w.write(row_number, 16, item.transition_friendly, black_trans_format)
                    w.write(row_number, 17, item.categories_str or "", black_value_format)  # Categories
                    w.write(row_number, 18, item.entities_str or "", black_value_format)  # Entities
                    w.write(row_number, 19, item.cluster_str or "", black_value_format)  # Cluster
                    if getattr(item, 'window_id', None) is not None:
                        w.write(row_number, 20, item.window_id, black_value_format)  # Window ID
                    if getattr(item, 'tab_id', None) is not None:
                        w.write(row_number, 21, item.tab_id, black_value_format)  # Tab ID
                    if getattr(item, 'response_code', None) is not None:
                        w.write(row_number, 22, item.response_code, black_value_format)  # Response Code

                elif item.row_type.startswith("media"):
                    w.write_string(row_number, 0, item.row_type, blue_type_format)  # record_type
                    w.write(row_number, 1, friendly_date(item.timestamp), blue_date_format)  # date
                    w.write_string(row_number, 2, item.url, blue_url_format)  # URL
                    w.write_string(row_number, 3, item.title, blue_field_format)  # Title
                    w.write(row_number, 4, media_message(item), blue_value_format)
                    w.write(row_number, 5, item.interpretation, blue_value_format)  # Interpretation
                    w.write(row_number, 6, item.profile, blue_type_format)  # Profile
                    w.write(row_number, 7, item.source_item or '', blue_type_format)  # Source Item

                elif item.row_type.startswith("autofill"):
                    w.write_string(row_number, 0, item.row_type, red_type_format)  # record_type
                    w.write(row_number, 1, friendly_date(item.timestamp), red_date_format)  # date
                    w.write_string(row_number, 3, item.name, red_field_format)  # autofill field
                    w.write_string(row_number, 4, item.value, red_value_format)  # autofill value
                    w.write(row_number, 6, item.profile, red_type_format)  # Profile
                    w.write(row_number, 7, item.source_item or '', red_type_format)  # Source Item

                elif item.row_type.startswith("omnibox (prediction)"):
                    w.write_string(row_number, 0, item.row_type, red_type_format)  # record_type
                    w.write(row_number, 1, friendly_date(item.timestamp), red_date_format)  # date (none recorded)
                    w.write_string(row_number, 2, item.url, red_url_format)  # suggested URL
                    w.write_string(row_number, 3, item.name, red_field_format)  # omnibox text
                    w.write_string(row_number, 4, item.value, red_value_format)  # hits / misses
                    w.write(row_number, 5, item.interpretation, red_value_format)  # Interpretation
                    w.write(row_number, 6, item.profile, red_type_format)  # Profile
                    w.write(row_number, 7, item.source_item or '', red_type_format)  # Source Item

                elif item.row_type.startswith("download"):
                    w.write_string(row_number, 0, item.row_type, green_type_format)  # record_type
                    w.write(row_number, 1, friendly_date(item.timestamp), green_date_format)  # date
                    w.write_string(row_number, 2, item.url, green_url_format)  # download URL
                    w.write_string(row_number, 3, item.status_friendly, green_field_format)  # % complete
                    w.write_string(row_number, 4, item.value, green_value_format)  # download path
                    w.write_string(row_number, 5, item.interpretation or "", green_field_format)  # Interpretation (e.g. initiating tab URL)
                    w.write(row_number, 6, item.profile, green_type_format)  # Profile
                    w.write(row_number, 7, item.source_item or '', green_type_format)  # Source Item
                    w.write(row_number, 23, item.interrupt_reason_friendly, green_value_format)  # interrupt reason
                    w.write(row_number, 24, item.danger_type_friendly, green_value_format)  # danger type
                    w.write(row_number, 26, getattr(item, 'mime_type', None), green_value_format)  # MIME Type
                    w.write(row_number, 27, getattr(item, 'referrer', None), green_value_format)  # Referrer
                    w.write(row_number, 28, getattr(item, 'tab_url', None), green_value_format)  # Tab URL
                    open_friendly = ""
                    if item.opened == 1:
                        open_friendly = 'Yes'
                    elif item.opened == 0:
                        open_friendly = 'No'
                    w.write_string(row_number, 25, open_friendly, green_value_format)  # opened
                    w.write(row_number, 29, item.etag, green_value_format)  # ETag
                    w.write(row_number, 30, item.last_modified, green_value_format)  # Last Modified
                    write_etag_analysis(row_number, item, green_value_format)
                    request_headers = getattr(item, 'request_headers', None)
                    if request_headers:
                        w.write(row_number, 32, str(request_headers), green_value_format)  # headers

                elif item.row_type.startswith("bookmark folder"):
                    w.write_string(row_number, 0, item.row_type, red_type_format)  # record_type
                    w.write(row_number, 1, friendly_date(item.timestamp), red_date_format)  # date
                    w.write_string(row_number, 3, item.name, red_value_format)  # bookmark name
                    w.write_string(row_number, 4, item.value, red_value_format)  # bookmark folder
                    w.write(row_number, 6, item.profile, red_value_format)  # Profile
                    w.write(row_number, 7, item.source_item or '', red_value_format)  # Source Item

                elif item.row_type.startswith("bookmark"):
                    w.write_string(row_number, 0, item.row_type, red_type_format)  # record_type
                    w.write(row_number, 1, friendly_date(item.timestamp), red_date_format)  # date
                    w.write_string(row_number, 2, item.url, red_url_format)  # URL
                    w.write_string(row_number, 3, item.name, red_value_format)  # bookmark name
                    w.write_string(row_number, 4, item.value, red_value_format)  # bookmark folder
                    w.write(row_number, 6, item.profile, red_value_format)  # Profile
                    w.write(row_number, 7, item.source_item or '', red_value_format)  # Source Item

                elif item.row_type.startswith(("top site", "ntp custom link")):
                    w.write_string(row_number, 0, item.row_type, red_type_format)  # record_type
                    w.write(row_number, 1, friendly_date(item.timestamp), red_date_format)  # date (v3 Top Sites only)
                    w.write_string(row_number, 2, item.url, red_url_format)  # tile URL
                    w.write_string(row_number, 3, item.name, red_field_format)  # tile title
                    w.write_string(row_number, 4, item.value, red_value_format)  # labeled fields
                    w.write(row_number, 5, item.interpretation, red_value_format)  # Interpretation
                    w.write(row_number, 6, item.profile, red_type_format)  # Profile
                    w.write(row_number, 7, item.source_item, red_type_format)  # Source Item

                elif item.row_type.startswith("cookie"):
                    w.write_string(row_number, 0, item.row_type, gray_type_format)  # record_type
                    w.write(row_number, 1, friendly_date(item.timestamp), gray_date_format)  # date
                    w.write_string(row_number, 2, item.url, gray_url_format)  # URL
                    w.write_string(row_number, 3, item.name, gray_field_format)  # cookie name
                    w.write_string(row_number, 4, item.value, gray_value_format)  # cookie value
                    w.write(row_number, 5, item.interpretation, gray_value_format)  # cookie interpretation
                    w.write(row_number, 6, item.profile, gray_value_format)  # Profile
                    w.write(row_number, 7, item.source_item or '', gray_value_format)  # Source Item

                elif item.row_type.startswith("cache"):
                    w.write_string(row_number, 0, item.row_type, gray_type_format)  # record_type
                    w.write(row_number, 1, friendly_date(item.timestamp), gray_date_format)  # date
                    try:
                        w.write_string(row_number, 2, item.url, gray_url_format)  # URL
                    except Exception as e:
                        print(e, item.url, item.location)
                    w.write_string(row_number, 3, item.data_summary, gray_field_format)   # type (size) // image/jpeg (35 bytes)
                    w.write_string(row_number, 4, item.locations, gray_value_format)
                    w.write(row_number, 5, item.interpretation, gray_value_format)  # cookie interpretation
                    w.write(row_number, 6, item.profile, gray_value_format)  # Profile
                    w.write(row_number, 7, item.source_item or '', gray_value_format)  # Source Item
                    w.write(row_number, 29, item.etag, gray_value_format)  # ETag
                    w.write(row_number, 30, item.last_modified, gray_value_format)  # Last Modified
                    write_etag_analysis(row_number, item, gray_value_format)
                    w.write(row_number, 32, item.http_headers_str, gray_value_format)  # headers
                    w.write(row_number, 33, item.body_sha256, gray_value_format)  # Body SHA256

                elif item.row_type.startswith("local storage"):
                    w.write_string(row_number, 0, item.row_type, gray_type_format)  # record_type
                    w.write(row_number, 1, friendly_date(item.timestamp), gray_date_format)  # date
                    w.write_string(row_number, 2, item.url, gray_url_format)  # URL
                    w.write_string(row_number, 3, item.name, gray_field_format)  # cookie name
                    w.write_string(row_number, 4, item.value, gray_value_format)  # cookie value
                    w.write(row_number, 5, item.interpretation, gray_value_format)  # cookie interpretation
                    w.write(row_number, 6, item.profile, gray_value_format)  # Profile
                    w.write(row_number, 7, item.source_item or '', gray_value_format)  # Source Item

                elif item.row_type.startswith("login"):
                    w.write_string(row_number, 0, item.row_type, red_type_format)  # record_type
                    w.write(row_number, 1, friendly_date(item.timestamp), red_date_format)  # date
                    w.write_string(row_number, 2, item.url, red_url_format)  # URL
                    w.write_string(row_number, 3, item.name, red_field_format)  # form field name
                    w.write_string(row_number, 4, item.value, red_value_format)  # username or pw value
                    w.write_string(row_number, 5, item.interpretation, red_value_format)  # interpretation
                    w.write(row_number, 6, item.profile, red_value_format)  # Profile
                    w.write(row_number, 7, item.source_item or '', red_value_format)  # Source Item

                elif item.row_type.startswith("omnibox (shortcut)"):
                    w.write_string(row_number, 0, item.row_type, red_type_format)  # record_type
                    w.write(row_number, 1, friendly_date(item.timestamp), red_date_format)  # last chosen
                    w.write_string(row_number, 2, item.url, red_url_format)  # URL opened
                    w.write_string(row_number, 3, item.name, red_field_format)  # omnibox text
                    w.write_string(row_number, 4, item.value, red_value_format)  # match type, hits, suggestion
                    w.write(row_number, 5, item.interpretation, red_value_format)  # Interpretation
                    w.write(row_number, 6, item.profile, red_type_format)  # Profile
                    w.write(row_number, 7, item.source_item or '', red_type_format)  # Source Item
                    # write_string, not write: a text transition from an edited database
                    # such as "{=...}" would otherwise become an array formula.
                    w.write_string(row_number, 16, item.transition, red_value_format)  # Transition

                elif item.row_type.startswith("session"):
                    w.write_string(row_number, 0, item.row_type, blue_type_format)  # record_type
                    w.write(row_number, 1, friendly_date(item.timestamp), blue_date_format)  # date
                    w.write_string(row_number, 2, item.url or '', blue_url_format)  # URL
                    w.write_string(row_number, 3, item.name or '', blue_field_format)  # title
                    w.write_string(row_number, 4, item.value or '', blue_value_format)  # value
                    w.write(row_number, 5, item.interpretation, blue_value_format)  # interpretation
                    w.write(row_number, 6, item.profile, blue_value_format)  # Profile
                    w.write(row_number, 7, item.source_item or '', blue_value_format)  # Source Item
                    w.write(row_number, 16, getattr(item, 'transition_type', ''), blue_field_format)  # Transition
                    # Session-specific: Window ID, Tab ID, Response Code
                    session_id = getattr(item, 'session_id', None)
                    http_status = getattr(item, 'http_status', None)
                    if http_status is not None:
                        w.write(row_number, 22, http_status, blue_value_format)  # Response Code

                    # The parser has already found each row's window. Tab IDs repeat between
                    # profiles, and between an older Chrome's runs, so they can't be looked
                    # up again here. A window's own row has its ID in session_id too.
                    window_id = getattr(item, 'window_id', None)
                    if window_id is not None:
                        w.write(row_number, 20, window_id, blue_value_format)  # Window ID
                    if session_id is not None and not ('window' in item.row_type and session_id == window_id):
                        w.write(row_number, 21, session_id, blue_value_format)  # Tab ID

                    # Emit additional red "session (form data)" rows for interesting form elements
                    interesting_form_types = ('text', 'textarea', 'password', 'file', 'search', 'email', 'url')
                    page_state = getattr(item, 'page_state', None)
                    if page_state and page_state.top_frame and page_state.top_frame.form_elements:
                        for fe in page_state.top_frame.form_elements:
                            if fe.type not in interesting_form_types:
                                continue
                            if not fe.values or not any(v.strip() for v in fe.values):
                                continue
                            form_name = fe.name or '(unnamed)'
                            form_value = fe.values[0]
                            # Deduplicate: skip if same URL + name + value + timestamp already emitted
                            dedup_key = (item.url, form_name, fe.type, form_value, friendly_date(item.timestamp))
                            if dedup_key in seen_session_form_data:
                                continue
                            seen_session_form_data.add(dedup_key)
                            row_number += 1
                            w.write_string(row_number, 0, 'session (form data)', red_type_format)
                            w.write(row_number, 1, friendly_date(item.timestamp), red_date_format)
                            w.write_string(row_number, 2, item.url or '', red_url_format)
                            w.write_string(row_number, 3, f'{form_name} [{fe.type}]', red_field_format)
                            w.write_string(row_number, 4, form_value, red_value_format)
                            w.write(row_number, 6, item.profile, red_type_format)
                            w.write(row_number, 7, item.source_item or '', red_type_format)  # Source Item

                        # Also check child iframes for file uploads
                        if page_state and page_state.top_frame and page_state.top_frame.children:
                            for child in page_state.top_frame.children:
                                if not child or not child.form_elements:
                                    continue
                                for fe in child.form_elements:
                                    if fe.type != 'file' or not fe.values or not any(v.strip() for v in fe.values):
                                        continue
                                    form_value = fe.values[0]
                                    dedup_key = (item.url, '(iframe file)', 'file', form_value, friendly_date(item.timestamp))
                                    if dedup_key in seen_session_form_data:
                                        continue
                                    seen_session_form_data.add(dedup_key)
                                    row_number += 1
                                    w.write_string(row_number, 0, 'session (form data)', red_type_format)
                                    w.write(row_number, 1, friendly_date(item.timestamp), red_date_format)
                                    w.write_string(row_number, 2, child.url or item.url or '', red_url_format)
                                    w.write_string(row_number, 3, f'(iframe file) [file]', red_field_format)
                                    w.write_string(row_number, 4, form_value, red_value_format)
                                    w.write(row_number, 6, item.profile, red_type_format)
                                    w.write(row_number, 7, item.source_item or '', red_type_format)  # Source Item

                        # Emit referenced_files as emphasis rows (file paths referenced by the page)
                        if page_state and page_state.referenced_files:
                            for ref_file in page_state.referenced_files:
                                if not ref_file or not ref_file.strip():
                                    continue
                                dedup_key = (item.url, '(referenced file)', 'file', ref_file, friendly_date(item.timestamp))
                                if dedup_key in seen_session_form_data:
                                    continue
                                seen_session_form_data.add(dedup_key)
                                row_number += 1
                                w.write_string(row_number, 0, 'session (form data)', red_type_format)
                                w.write(row_number, 1, friendly_date(item.timestamp), red_date_format)
                                w.write_string(row_number, 2, item.url or '', red_url_format)
                                w.write_string(row_number, 3, '(referenced file) [file]', red_field_format)
                                w.write_string(row_number, 4, ref_file, red_value_format)
                                w.write(row_number, 6, item.profile, red_type_format)
                                w.write(row_number, 7, item.source_item or '', red_type_format)  # Source Item

                elif item.row_type.startswith(("permission action", "profile creation", "notification")):
                    w.write_string(row_number, 0, item.row_type, blue_type_format)  # record_type
                    w.write(row_number, 1, friendly_date(item.timestamp), blue_date_format)  # date
                    w.write_string(row_number, 2, item.url, blue_url_format)  # URL
                    w.write_string(row_number, 3, item.name, blue_field_format)  # key
                    w.write_string(row_number, 4, item.value, blue_value_format)  # value
                    w.write(row_number, 5, item.interpretation, blue_value_format)  # interpretation
                    w.write(row_number, 6, item.profile, blue_value_format)  # Profile
                    w.write(row_number, 7, item.source_item or '', blue_value_format)  # Source Item

                elif item.row_type.startswith("preference"):
                    w.write_string(row_number, 0, item.row_type, gray_type_format)  # record_type
                    w.write(row_number, 1, friendly_date(item.timestamp), gray_date_format)  # date
                    w.write_string(row_number, 2, item.url, gray_url_format)  # URL
                    w.write_string(row_number, 3, item.name, gray_field_format)  # form field name
                    w.write_string(row_number, 4, item.value, gray_value_format)  # value
                    w.write(row_number, 5, item.interpretation, gray_value_format)  # interpretation
                    w.write(row_number, 6, item.profile, gray_value_format)  # Profile
                    w.write(row_number, 7, item.source_item or '', gray_value_format)  # Source Item

                elif item.row_type.startswith("site setting"):
                    w.write_string(row_number, 0, item.row_type, gray_type_format)  # record_type
                    w.write(row_number, 1, friendly_date(item.timestamp), gray_date_format)  # date
                    w.write_string(row_number, 2, item.url, gray_url_format)  # URL
                    w.write_string(row_number, 3, item.name, gray_field_format)  # form field name
                    w.write_string(row_number, 4, item.value, gray_value_format)  # username or pw value
                    w.write(row_number, 5, item.interpretation, gray_value_format)  # interpretation
                    w.write(row_number, 6, item.profile, gray_value_format)  # Profile
                    w.write(row_number, 7, item.source_item or '', gray_value_format)  # Source Item

                elif item.row_type.startswith("extension"):
                    w.write_string(row_number, 0, item.row_type, blue_type_format)  # record_type
                    w.write(row_number, 1, friendly_date(item.timestamp), blue_date_format)  # date
                    w.write_string(row_number, 2, item.url, blue_url_format)  # URL (ext_id)
                    w.write_string(row_number, 3, item.name, blue_field_format)  # extension name [id]
                    w.write_string(row_number, 4, item.value, blue_value_format)  # installed/updated
                    w.write(row_number, 5, item.interpretation, blue_value_format)  # location + host scope
                    w.write(row_number, 6, item.profile, blue_value_format)  # Profile
                    w.write(row_number, 7, item.source_item or '', blue_value_format)  # Source Item

                # Set on logins, bookmarks and visits that have sync metadata in their own file.
                if getattr(item, 'sync_state', None):
                    w.write_string(row_number, 34, item.sync_state, black_value_format)

            except Exception as e:
                log.error(f'Failed to write row to XLSX: {e}')

            row_number += 1

        # Formatting
        w.freeze_panes(2, 0)  # Freeze top row
        # Items with no usable timestamp are sorted to the end (see timeline_sort_key)
        # rather than dated to the epoch and hidden, so no row filter is applied here.
        w.autofilter(1, 0, row_number, 34)  # Add autofilter

        ##############################
        # Storage worksheet
        ##############################
        s = RolloverWorksheet(workbook, 'Storage', get_unique_sheet_name)
        used_sheet_names.add('storage')
        # Title bar
        s.merge_range('A1:G1', f'Hindsight Internet History Forensics (v{__version__}) - Storage', title_header_format)
        s.merge_range('H1:L1', 'Backing Database Specific', center_header_format)
        s.merge_range('M1:P1', 'FileSystem Specific', center_header_format)

        # Write column headers
        s.write(1, 0, 'Type', header_format)
        s.write(1, 1, 'Origin', header_format)
        s.write(1, 2, 'Key', header_format)
        s.write(1, 3, 'Value', header_format)
        s.write(1, 4, f'Modification Time ({self.timezone})', header_format)
        s.write(1, 5, 'Interpretation', header_format)
        s.write(1, 6, 'Profile', header_format)
        s.write(1, 7, 'Source Item', header_format)
        s.write(1, 8, 'Database', header_format)
        s.write(1, 9, 'Object Store', header_format)
        s.write(1, 10, 'Sequence', header_format)
        s.write(1, 11, 'State', header_format)
        s.write(1, 12, 'File Exists?', header_format)
        s.write(1, 13, 'File Size (bytes)', header_format)
        s.write(1, 14, 'File Type (Confidence %)', header_format)
        s.write(1, 15, 'File SHA256', header_format)

        # Set column widths
        s.set_column('A:A', 16)  # Type
        s.set_column('B:B', 30)  # Origin
        s.set_column('C:C', 35)  # Key
        s.set_column('D:D', 60)  # Value
        s.set_column('E:E', 16)  # Mod Time
        s.set_column('F:F', 50)  # Interpretation
        s.set_column('G:G', 50)  # Profile
        s.set_column('H:H', 50)  # Source Path
        s.set_column('I:I', 16)  # Database
        s.set_column('J:J', 24)  # Object Store
        s.set_column('K:K', 8)   # Seq
        s.set_column('L:L', 8)   # State
        s.set_column('M:M', 8)   # Exists
        s.set_column('N:N', 16)  # Size
        s.set_column('O:O', 25)  # Type
        s.set_column('P:P', 66)  # SHA256 (64 hex characters)

        # Start at the row after the headers, and begin writing out the items in parsed_artifacts
        row_number = 2
        for item in self.parsed_storage:
            if item.row_type.startswith("service worker"):
                # Rendered on the dedicated Service Workers sheet below.
                continue
            try:
                if item.row_type.startswith("file system"):
                    s.write_string(row_number, 0, item.row_type, black_type_format)
                    s.write_string(row_number, 1, item.origin, black_url_format)
                    s.write_string(row_number, 2, item.key, black_field_format)
                    s.write_string(row_number, 3, item.value, black_value_format)
                    s.write(row_number, 4, friendly_date(item.last_modified), black_date_format)
                    s.write(row_number, 5, item.interpretation, black_value_format)
                    s.write(row_number, 6, item.profile, black_value_format)
                    s.write(row_number, 7, (profile_relative_path(item.source_path, item.profile) or ''), black_value_format)
                    s.write_number(row_number, 10, item.seq, black_value_format)
                    s.write_string(row_number, 11, item.state, black_value_format)
                    s.write(row_number, 12, item.file_exists, black_value_format)
                    s.write(row_number, 13, item.file_size, black_value_format)
                    s.write(row_number, 14, item.magic_results, black_value_format)
                    s.write(row_number, 15, item.file_sha256, black_value_format)

                elif item.row_type.startswith(("local storage", "session storage")):
                    s.write_string(row_number, 0, item.row_type, black_type_format)
                    s.write_string(row_number, 1, item.origin, black_url_format)
                    s.write_string(row_number, 2, item.key, black_field_format)
                    s.write(row_number, 3, item.value, black_value_format)
                    s.write(row_number, 4, friendly_date(item.last_modified), black_date_format)
                    s.write(row_number, 5, item.interpretation, black_value_format)
                    s.write(row_number, 6, item.profile, black_value_format)
                    s.write(row_number, 7, (profile_relative_path(item.source_path, item.profile) or ''), black_value_format)
                    s.write_number(row_number, 10, item.seq, black_value_format)
                    s.write_string(row_number, 11, item.state, black_value_format)

                elif item.row_type.startswith("indexeddb"):
                    s.write_string(row_number, 0, item.row_type, black_type_format)
                    s.write_string(row_number, 1, item.origin, black_url_format)
                    s.write_string(row_number, 2, item.key, black_field_format)
                    s.write_string(row_number, 3, item.value, black_value_format)
                    s.write(row_number, 5, item.interpretation, black_value_format)
                    s.write(row_number, 6, item.profile, black_value_format)
                    s.write(row_number, 7, (profile_relative_path(item.source_path, item.profile) or ''), black_value_format)
                    s.write(row_number, 8, item.database, black_value_format)
                    s.write(row_number, 9, item.object_store, black_value_format)
                    s.write_number(row_number, 10, item.seq, black_value_format)
                    s.write_string(row_number, 11, item.state, black_value_format)

                else:
                    s.write_string(row_number, 0, item.row_type, black_type_format)
                    s.write_string(row_number, 1, item.origin, black_url_format)
                    s.write_string(row_number, 2, item.key, black_field_format)
                    s.write_string(row_number, 3, item.value, black_value_format)
                    s.write(row_number, 5, item.interpretation, black_value_format)
                    s.write(row_number, 6, item.profile, black_value_format)
                    s.write(row_number, 7, (profile_relative_path(item.source_path, item.profile) or ''), black_value_format)
                    # s.write(row_number, 8, item.database, black_value_format)
                    s.write_number(row_number, 10, item.seq, black_value_format)
                    s.write_string(row_number, 11, item.state, black_value_format)

            except Exception as e:
                log.error(f'Failed to write row to XLSX: {e}')

            row_number += 1

        # Formatting
        s.freeze_panes(2, 0)  # Freeze top row
        # 14, not 12: the range stopped short of File Type before the SHA256 column
        # was added, leaving the last column(s) outside the filter.
        s.autofilter(1, 0, row_number, 15)  # Add autofilter

        #########################################
        # Service Workers worksheet
        #########################################
        sw = RolloverWorksheet(workbook, 'Service Workers', get_unique_sheet_name)
        used_sheet_names.add('service workers')

        # Title bar
        sw.merge_range('A1:G1', f'Hindsight Internet History Forensics (v{__version__}) - Service Workers',
                       title_header_format)
        sw.merge_range('H1:K1', 'IDs', center_header_format)
        sw.merge_range('L1:S1', 'Registration', center_header_format)
        sw.merge_range('T1:AD1', 'HTTP / Body', center_header_format)
        sw.merge_range('AE1:AF1', 'CacheStorage', center_header_format)
        sw.merge_range('AG1:AH1', 'Secondary Times', center_header_format)
        sw.merge_range('AI1:AJ1', 'LDB Record', center_header_format)

        # Body Size (on-disk) and Resource Size (LDB) are paired; same for the
        # two SHA256 columns. On a merged Resource+Body row both pairs are
        # populated; the SHA256 Match cell flags any drift between the LDB-
        # recorded hash and the bytes actually on disk.
        sw_columns = [
            ('Type', 22),
            ('Scope / Origin', 35),
            ('Key', 45),
            ('Value', 50),
            (f'Modification Time ({self.timezone})', 22),
            ('Profile', 30),
            ('Source Item', 30),
            ('Registration ID', 10),
            ('Version ID', 10),
            ('Resource ID', 10),
            ('Resource State', 12),
            ('Is Active', 9),
            ('Has Fetch Handler', 11),
            ('Script Type', 11),
            ('Update Via Cache', 12),
            ('Nav Preload Enabled', 11),
            ('Nav Preload Header', 20),
            ('Total Resource Size (bytes)', 14),
            (f'Script Response Time ({self.timezone})', 22),
            ('HTTP Status', 14),
            ('Content / MIME Type', 22),
            ('Request Method', 9),
            ('Response Status', 10),
            ('Response Type', 16),
            ('Final URL', 40),
            ('Body Size (on-disk)', 12),
            ('Resource Size (LDB)', 12),
            ('Body SHA256 (on-disk)', 30),
            ('LDB SHA256', 30),
            ('SHA256 Match', 11),
            ('Cache Name', 30),
            ('Cache UUID', 36),
            (f'Response Time ({self.timezone})', 22),
            (f'Request Time ({self.timezone})', 22),
            ('Sequence', 8),
            ('State', 8),
        ]
        for col_idx, (header, width) in enumerate(sw_columns):
            sw.write(1, col_idx, header, header_format)
            sw.set_column(col_idx, col_idx, width)

        # Nested layout: Origin -> Registration -> Resource -> Script Body,
        # with User Data and Cache Storage as per-origin sub-sections. Mirrors
        # Chromium's data model so investigators can read each SW's lifecycle
        # top-to-bottom. Historical LDB log entries (older Live rows, Deleted
        # tombstones) render inline in gray italics under their primary row.

        # Per-sheet formats (depth + style combinations).
        sw_origin_header_fmt = workbook.add_format({
            'font_color': 'white', 'bg_color': '#595959', 'bold': True, 'align': 'left'})
        sw_section_fmt = workbook.add_format({
            'font_color': 'white', 'bg_color': '#808080', 'bold': True,
            'italic': True, 'align': 'left'})
        sw_cache_name_fmt = workbook.add_format({
            'font_color': 'black', 'bg_color': '#E7E6E6', 'bold': True,
            'italic': True, 'indent': 1, 'align': 'left'})

        reg_type_fmt = workbook.add_format(
            {'font_color': 'black', 'bold': True, 'indent': 1, 'align': 'left'})
        reg_type_hist_fmt = workbook.add_format(
            {'font_color': 'gray', 'italic': True, 'indent': 1, 'align': 'left'})
        res_type_fmt = workbook.add_format(
            {'font_color': 'black', 'indent': 2, 'align': 'left'})
        res_type_hist_fmt = workbook.add_format(
            {'font_color': 'gray', 'italic': True, 'indent': 2, 'align': 'left'})
        body_type_fmt = workbook.add_format(
            {'font_color': 'black', 'indent': 3, 'align': 'left'})
        body_type_mismatch_fmt = workbook.add_format(
            {'font_color': 'red', 'bold': True, 'indent': 3, 'align': 'left'})
        ud_type_fmt = workbook.add_format(
            {'font_color': 'black', 'indent': 2, 'align': 'left'})
        ud_type_hist_fmt = workbook.add_format(
            {'font_color': 'gray', 'italic': True, 'indent': 2, 'align': 'left'})
        cache_entry_fmt = workbook.add_format(
            {'font_color': 'black', 'indent': 3, 'align': 'left'})

        def _g(item, name):
            return getattr(item, name, None)

        sw_rows = [it for it in self.parsed_storage if it.row_type.startswith('service worker')]

        # version_id -> registration_id, derived from registration rows. Lets
        # us nest resources (which only carry version_id) under the right reg.
        version_to_reg = {}
        for it in sw_rows:
            if it.row_type == 'service worker (registration)':
                v = _g(it, 'version_id')
                r = _g(it, 'registration_id')
                if v is not None and r is not None:
                    version_to_reg.setdefault(v, r)

        # Build the per-origin tree.
        from collections import defaultdict
        origins = defaultdict(lambda: {
            'reg_groups': defaultdict(list),      # (reg_id, version_id) -> rows
            'orphans': [],
            'detached_resources': defaultdict(lambda: defaultdict(list)),  # version -> res_id -> rows
            'user_data': [],
            'caches': defaultdict(list),          # cache_name -> rows
        })
        body_by_resource = defaultdict(list)     # resource_id -> [script body items]

        for it in sw_rows:
            rt = it.row_type
            origin = it.origin or '(unknown origin)'
            if rt == 'service worker (registration)':
                key = (_g(it, 'registration_id'), _g(it, 'version_id'))
                origins[origin]['reg_groups'][key].append(it)
            elif rt == 'service worker (orphan registration)':
                origins[origin]['orphans'].append(it)
            elif rt == 'service worker (resource)':
                v = _g(it, 'version_id')
                reg_id = version_to_reg.get(v)
                if reg_id is not None:
                    origins[origin]['reg_groups'][(reg_id, v)].append(it)
                else:
                    origins[origin]['detached_resources'][v][_g(it, 'resource_id')].append(it)
            elif rt == 'service worker (script body)':
                res_id = _g(it, 'resource_id')
                body_by_resource[res_id].append(it)
            elif rt == 'service worker (cache storage)':
                name = _g(it, 'cache_name') or '(unnamed cache)'
                origins[origin]['caches'][name].append(it)
            else:
                # user data (push subscription, devtools events, sync stubs, etc.)
                origins[origin]['user_data'].append(it)

        # Friendly Type column labels per row_type.
        def _type_label(it):
            rt = it.row_type
            if rt == 'service worker (registration)':
                return 'Registration'
            if rt == 'service worker (orphan registration)':
                return 'Registration (orphan)'
            if rt == 'service worker (resource)':
                return 'Resource'
            if rt == 'service worker (script body)':
                return 'Script Body'
            if rt == 'service worker (cache storage)':
                return 'Cache Entry'
            # user data variants: strip the "service worker (" prefix
            if rt.startswith('service worker (') and rt.endswith(')'):
                return rt[len('service worker ('):-1].title()
            return rt

        def write_row(row, item, type_fmt, body_value_fmt, body_date_fmt, body_url_fmt,
                      body=None):
            """Emit one item row using the supplied formats. If `body` is supplied
            (Resource + Script Body merge), body-derived fields (HTTP status,
            on-disk size+hash, response/request times) come from the body item
            while LDB-recorded fields stay on `item`. Cells stay blank when the
            field doesn't apply to either."""
            # Body-derived fields fall back to `item` when no body is supplied.
            # That's how standalone Script Body rows (orphans) work — they pass
            # the script-body item as `item` directly.
            bsrc = body if body is not None else item

            # When merging in a body, prefer its response_time as Modification
            # Time (it's the most actionable timestamp for "when this body was
            # fetched"); otherwise keep the item's own last_modified.
            mod_time = item.last_modified
            if body is not None and _g(body, 'response_time'):
                mod_time = body.response_time

            sw.write_string(row, 0, _type_label(item), type_fmt)
            sw.write_string(row, 1, item.origin or '', body_url_fmt)
            sw.write_string(row, 2, item.key or '', body_value_fmt)
            sw.write(row, 3, item.value or '', body_value_fmt)
            sw.write(row, 4, friendly_date(mod_time), body_date_fmt)
            sw.write_string(row, 5, item.profile or '', body_value_fmt)
            sw.write_string(row, 6, (profile_relative_path(item.source_path, item.profile) or ''), body_value_fmt)

            reg_id = _g(item, 'registration_id')
            if reg_id is not None:
                sw.write_number(row, 7, reg_id, body_value_fmt)
            ver_id = _g(item, 'version_id')
            if ver_id is None and body is not None:
                ver_id = _g(body, 'version_id')
            if ver_id is not None:
                sw.write_number(row, 8, ver_id, body_value_fmt)
            res_id = _g(item, 'resource_id')
            if res_id is None and body is not None:
                res_id = _g(body, 'resource_id')
            if res_id is not None:
                sw.write_number(row, 9, res_id, body_value_fmt)
            if _g(item, 'resource_state'):
                sw.write_string(row, 10, item.resource_state, body_value_fmt)

            # Booleans rendered as text so historical/gray formats apply uniformly.
            is_active = _g(item, 'is_active')
            if is_active is not None:
                sw.write_string(row, 11, 'Yes' if is_active else 'No', body_value_fmt)
            hfh = _g(item, 'has_fetch_handler')
            if hfh is not None:
                sw.write_string(row, 12, 'Yes' if hfh else 'No', body_value_fmt)
            if _g(item, 'script_type'):
                sw.write_string(row, 13, item.script_type, body_value_fmt)
            if _g(item, 'update_via_cache'):
                sw.write_string(row, 14, item.update_via_cache, body_value_fmt)
            npe = _g(item, 'navigation_preload_enabled')
            if npe is not None:
                sw.write_string(row, 15, 'Yes' if npe else 'No', body_value_fmt)
            if _g(item, 'navigation_preload_header'):
                sw.write_string(row, 16, item.navigation_preload_header, body_value_fmt)
            rts = _g(item, 'resources_total_size_bytes')
            if rts is not None:
                sw.write_number(row, 17, rts, body_value_fmt)
            if _g(item, 'script_response_time'):
                sw.write(row, 18, friendly_date(item.script_response_time), body_date_fmt)

            # HTTP / response fields — from bsrc (body when merging, else item).
            if _g(bsrc, 'http_status'):
                sw.write_string(row, 19, str(bsrc.http_status), body_value_fmt)
            content_type = _g(bsrc, 'content_type') or _g(bsrc, 'response_mime_type')
            if content_type:
                sw.write_string(row, 20, content_type, body_value_fmt)
            if _g(bsrc, 'request_method'):
                sw.write_string(row, 21, bsrc.request_method, body_value_fmt)
            rs = _g(bsrc, 'response_status')
            if rs is not None:
                status_str = f'{rs} {_g(bsrc, "response_status_text") or ""}'.strip()
                sw.write_string(row, 22, status_str, body_value_fmt)
            if _g(bsrc, 'response_type'):
                sw.write_string(row, 23, bsrc.response_type, body_value_fmt)
            if _g(bsrc, 'final_url'):
                sw.write_string(row, 24, bsrc.final_url, body_url_fmt)

            # Size + SHA256 column pairs: on-disk values (from bsrc) and
            # LDB-recorded values (from item) shown side-by-side so investigators
            # can spot drift even without an explicit MISMATCH flag.
            disk_size = _g(bsrc, 'body_size')
            if disk_size is not None:
                sw.write_number(row, 25, disk_size, body_value_fmt)
            ldb_size = _g(item, 'size_bytes')
            if ldb_size is not None:
                sw.write_number(row, 26, ldb_size, body_value_fmt)
            disk_sha = _g(bsrc, 'body_sha256')
            if disk_sha:
                sw.write_string(row, 27, disk_sha, body_value_fmt)
            ldb_sha = _g(item, 'sha256_checksum')
            if ldb_sha:
                sw.write_string(row, 28, ldb_sha, body_value_fmt)
            sha_match = _g(bsrc, 'body_sha256_match')
            if sha_match is True:
                sw.write_string(row, 29, 'Yes', body_value_fmt)
            elif sha_match is False:
                # Force red for mismatches even on otherwise-gray historical rows;
                # this is the highest-priority forensic signal on the sheet.
                sw.write_string(row, 29, 'MISMATCH', red_value_format)

            if _g(item, 'cache_name'):
                sw.write_string(row, 30, item.cache_name, body_value_fmt)
            if _g(item, 'cache_uuid'):
                sw.write_string(row, 31, item.cache_uuid, body_value_fmt)

            rt = _g(bsrc, 'response_time')
            # Don't duplicate when response_time is already in Modification Time.
            if rt and rt is not mod_time:
                sw.write(row, 32, friendly_date(rt), body_date_fmt)
            req_t = _g(bsrc, 'request_time')
            if req_t:
                sw.write(row, 33, friendly_date(req_t), body_date_fmt)

            seq = _g(item, 'seq')
            if seq is not None:
                sw.write_number(row, 34, seq, body_value_fmt)
            if _g(item, 'state'):
                sw.write_string(row, 35, item.state, body_value_fmt)

        # Walk the tree and emit rows.
        sw_row = 2
        last_col = len(sw_columns) - 1

        def emit_log_group(items, primary_fmt, historical_fmt):
            """Render a group of LDB log entries sharing a logical key. Highest-seq
            Live row is the primary (full color); the rest are historical (gray
            italic)."""
            nonlocal sw_row
            items.sort(key=lambda x: -(getattr(x, 'seq', 0) or 0))
            primary_emitted = False
            for it in items:
                is_primary = (not primary_emitted) and (getattr(it, 'state', None) == 'Live')
                if is_primary:
                    primary_emitted = True
                    write_row(sw_row, it, primary_fmt,
                              black_value_format, black_date_format, black_url_format)
                else:
                    write_row(sw_row, it, historical_fmt,
                              gray_value_format, gray_date_format, gray_url_format)
                sw_row += 1
            # If nothing was Live, every row stays gray — accurately reflecting
            # that the registration/resource has been removed from the LDB.

        def emit_resource_group(res_list, body_list):
            """Emit one resource_id's log entries, merging its ScriptCache body
            (if any) onto the primary Live row. Historical resource entries are
            never body-merged (the body reflects current state only). If no
            Live row exists, the body — if present — emits as its own row at
            resource depth."""
            nonlocal sw_row
            res_list.sort(key=lambda x: -(getattr(x, 'seq', 0) or 0))
            # Typically one body per resource_id; multiple only on hash
            # collisions or stale disk_cache entries. Merge the first, emit
            # any extras as standalone rows after the group.
            primary_body = body_list[0] if body_list else None
            extra_bodies = body_list[1:] if body_list else []

            primary_emitted = False
            for it in res_list:
                is_primary = (not primary_emitted) and (getattr(it, 'state', None) == 'Live')
                if is_primary:
                    primary_emitted = True
                    write_row(sw_row, it, res_type_fmt,
                              black_value_format, black_date_format, black_url_format,
                              body=primary_body)
                    sw_row += 1
                    primary_body = None  # consumed by the merge
                else:
                    write_row(sw_row, it, res_type_hist_fmt,
                              gray_value_format, gray_date_format, gray_url_format)
                    sw_row += 1

            # Body couldn't be merged (every resource log entry was Deleted /
            # tombstoned) — emit it on its own so the recovered bytes aren't
            # hidden.
            if primary_body is not None:
                write_row(sw_row, primary_body, res_type_fmt,
                          black_value_format, black_date_format, black_url_format)
                sw_row += 1
            for eb in extra_bodies:
                write_row(sw_row, eb, res_type_fmt,
                          black_value_format, black_date_format, black_url_format)
                sw_row += 1

        # Map ext_id -> name so chrome-extension:// origins can be annotated like elsewhere.
        ext_name_by_id = {}
        _inst = getattr(self, 'installed_extensions', None)
        if _inst and _inst.get('data'):
            for _e in _inst['data']:
                _eid, _nm = getattr(_e, 'ext_id', None), getattr(_e, 'name', None)
                if _eid and _nm:
                    ext_name_by_id[_eid] = _nm

        def annotate_origin(origin):
            prefix = 'chrome-extension://'
            if origin and origin.startswith(prefix):
                ext_id = origin[len(prefix):].split('/', 1)[0]
                name = ext_name_by_id.get(ext_id)
                if name:
                    return f'{origin} ({name})'
            return origin

        for origin in sorted(origins.keys()):
            data = origins[origin]
            # Origin merged bar
            sw.merge_range(sw_row, 0, sw_row, last_col, annotate_origin(origin), sw_origin_header_fmt)
            sw_row += 1

            # Sort registration groups: by reg_id asc, then version_id desc
            # (newest version first under each registration).
            sorted_reg_keys = sorted(
                data['reg_groups'].keys(),
                key=lambda k: ((k[0] is None, k[0] or 0), -(k[1] or 0)))
            for reg_key in sorted_reg_keys:
                rows_in_group = data['reg_groups'][reg_key]
                reg_items = [r for r in rows_in_group
                             if r.row_type == 'service worker (registration)']
                res_items = [r for r in rows_in_group
                             if r.row_type == 'service worker (resource)']

                if reg_items:
                    emit_log_group(reg_items, reg_type_fmt, reg_type_hist_fmt)

                # Resources for this version, grouped by resource_id. Each
                # resource_id's primary (highest-seq Live) row is merged with
                # its ScriptCache body so a single row carries both LDB-recorded
                # and on-disk fields. Historical resource log entries stay
                # un-merged in gray italic. Bodies with no matching Live row
                # emit as their own row at resource depth.
                res_by_id = defaultdict(list)
                for r in res_items:
                    res_by_id[_g(r, 'resource_id')].append(r)
                for res_id in sorted(res_by_id.keys(), key=lambda x: (x is None, x or 0)):
                    emit_resource_group(res_by_id[res_id], body_by_resource.pop(res_id, []))

            # Orphan REGID_TO_ORIGIN registrations (REG: was cleaned up).
            for orph in data['orphans']:
                write_row(sw_row, orph, reg_type_fmt,
                          black_value_format, black_date_format, black_url_format)
                sw_row += 1

            # Detached resources whose version_id never had a REG: record in this LDB.
            if data['detached_resources']:
                sw.merge_range(sw_row, 0, sw_row, last_col,
                               '─ Detached resources (no matching registration) ─',
                               sw_section_fmt)
                sw_row += 1
                for v_id in sorted(data['detached_resources'].keys(),
                                   key=lambda x: (x is None, -(x or 0))):
                    res_by_id = data['detached_resources'][v_id]
                    for res_id in sorted(res_by_id.keys(), key=lambda x: (x is None, x or 0)):
                        emit_resource_group(res_by_id[res_id],
                                            body_by_resource.pop(res_id, []))

            # User-data sub-section (push, devtools events, sync stubs, etc.)
            if data['user_data']:
                sw.merge_range(sw_row, 0, sw_row, last_col, '─ User Data ─', sw_section_fmt)
                sw_row += 1
                # Group by (registration_id, user_data_key) so multi-log-entry
                # subsystems collapse historical rows in gray.
                ud_groups = defaultdict(list)
                for ud in data['user_data']:
                    ud_groups[(_g(ud, 'registration_id'), _g(ud, 'user_data_key'))].append(ud)
                for k in sorted(ud_groups.keys(),
                                key=lambda x: ((x[0] is None, x[0] or 0), x[1] or '')):
                    emit_log_group(ud_groups[k], ud_type_fmt, ud_type_hist_fmt)

            # Cache Storage sub-section
            if data['caches']:
                sw.merge_range(sw_row, 0, sw_row, last_col, '─ Cache Storage ─', sw_section_fmt)
                sw_row += 1
                for cname in sorted(data['caches'].keys()):
                    entries = data['caches'][cname]
                    uuid = _g(entries[0], 'cache_uuid') if entries else ''
                    label = f'Cache "{cname}"' + (f'    ({uuid})' if uuid else '')
                    sw.merge_range(sw_row, 0, sw_row, last_col, label, sw_cache_name_fmt)
                    sw_row += 1
                    # CacheStorage entries don't have an LDB seq; sort by entry_time,
                    # newest first, and any with no time last.
                    entries.sort(key=lambda e: (_g(e, 'entry_time') is not None,
                                                utc_instant(_g(e, 'entry_time')) or 0),
                                 reverse=True)
                    for entry in entries:
                        write_row(sw_row, entry, cache_entry_fmt,
                                  black_value_format, black_date_format, black_url_format)
                        sw_row += 1

            # Blank row between origins for visual separation.
            sw_row += 1

        # Script bodies whose resource_id never appeared in any RES:/URES: log
        # entry — "ghost bodies" recovered from ScriptCache/ alone.
        ghosts = [b for blist in body_by_resource.values() for b in blist]
        if ghosts:
            sw.merge_range(sw_row, 0, sw_row, last_col,
                           'Orphaned Script Bodies  (recovered from ScriptCache/ — no matching LDB resource record)',
                           sw_origin_header_fmt)
            sw_row += 1
            for b in ghosts:
                mismatch = _g(b, 'body_sha256_match') is False
                fmt = body_type_mismatch_fmt if mismatch else body_type_fmt
                write_row(sw_row, b, fmt,
                          black_value_format, black_date_format, black_url_format)
                sw_row += 1

        sw.freeze_panes(2, 0)
        sw.autofilter(1, 0, sw_row, last_col)  # Add autofilter

        #########################################
        # Extension Data worksheet
        #########################################
        ext = RolloverWorksheet(workbook, 'Extension Data', get_unique_sheet_name)
        used_sheet_names.add('extension data')
        # Title bar
        ext.merge_range('A1:G1', f'Hindsight Internet History Forensics (v{__version__}) - Extension Data', title_header_format)
        ext.merge_range('H1:L1', 'Backing LevelDB Specific', center_header_format)

        # Write column headers
        ext.write(1, 0, 'Type', header_format)
        ext.write(1, 1, 'Extension Name', header_format)
        ext.write(1, 2, 'Extension ID', header_format)
        ext.write(1, 3, 'Key', header_format)
        ext.write(1, 4, 'Value', header_format)
        ext.write(1, 5, 'Interpretation', header_format)
        ext.write(1, 6, 'Profile', header_format)
        ext.write(1, 7, 'Source Item', header_format)
        ext.write(1, 8, 'Offset', header_format)
        ext.write(1, 9, 'Sequence', header_format)
        ext.write(1, 10, 'State', header_format)
        ext.write(1, 11, 'Was Compressed', header_format)

        # Set column widths
        ext.set_column('A:A', 16)  # Type
        ext.set_column('B:B', 30)  # ID
        ext.set_column('C:C', 30)  # Name
        ext.set_column('D:D', 35)  # Key
        ext.set_column('E:E', 70)  # Value
        ext.set_column('F:F', 40)  # Interpretation
        ext.set_column('G:G', 50)  # Profile
        ext.set_column('H:H', 50)  # Source Path
        ext.set_column('I:I', 12)  # Offset
        ext.set_column('J:J', 8)   # Seq
        ext.set_column('K:K', 8)   # State
        ext.set_column('L:L', 8)   # Was Compressed


        # Start at the row after the headers, and begin writing out the items in parsed_artifacts
        row_number = 2
        for item in self.parsed_extension_data:
            try:
                if item.row_type:
                    ext.write_string(row_number, 0, item.row_type, black_type_format)
                    ext.write(row_number, 1, item.extension_name, black_url_format)
                    ext.write_string(row_number, 2, item.extension_id, black_url_format)
                    ext.write_string(row_number, 3, item.key, black_field_format)
                    ext.write_string(row_number, 4, item.value, black_value_format)
                    ext.write(row_number, 5, item.interpretation, black_value_format)
                    ext.write(row_number, 6, item.profile, black_value_format)
                    ext.write(row_number, 7, (profile_relative_path(item.source_path, item.profile) or ''), black_value_format)
                    ext.write(row_number, 8, item.offset, black_value_format)
                    ext.write_number(row_number, 9, item.seq, black_value_format)
                    ext.write_string(row_number, 10, item.state, black_value_format)
                    ext.write(row_number, 11, item.was_compressed, black_flag_format)

            except Exception as e:
                log.error(f'Failed to write row to XLSX: {e}')

            row_number += 1

        # Formatting
        ext.freeze_panes(2, 0)  # Freeze top row
        ext.autofilter(1, 0, row_number, 12)  # Add autofilter

        #########################################
        # Sync Data worksheet
        #########################################
        sync_ws = RolloverWorksheet(workbook, 'Sync Data', get_unique_sheet_name)
        used_sheet_names.add('sync data')
        # Title bar
        sync_ws.merge_range('A1:E1', f'Hindsight Internet History Forensics (v{__version__}) - Sync Data', title_header_format)
        sync_ws.merge_range('F1:J1', 'Backing LevelDB Specific', center_header_format)
        sync_ws.merge_range('K1:L1', 'Entity Metadata Specific', center_header_format)

        # Write column headers
        sync_ws.write(1, 0, 'Type', header_format)
        sync_ws.write(1, 1, 'Key', header_format)
        sync_ws.write(1, 2, 'Value', header_format)
        sync_ws.write(1, 3, 'Interpretation', header_format)
        sync_ws.write(1, 4, 'Profile', header_format)
        sync_ws.write(1, 5, 'Source Item', header_format)
        sync_ws.write(1, 6, 'Offset', header_format)
        sync_ws.write(1, 7, 'Sequence', header_format)
        sync_ws.write(1, 8, 'State', header_format)
        sync_ws.write(1, 9, 'File Type', header_format)
        sync_ws.write(1, 10, 'Sync State', header_format)
        sync_ws.write(1, 11, 'Refers To', header_format)

        # Set column widths
        sync_ws.set_column('A:A', 20)  # Type
        sync_ws.set_column('B:B', 60)  # Key
        sync_ws.set_column('C:C', 70)  # Value
        sync_ws.set_column('D:D', 40)  # Interpretation
        sync_ws.set_column('E:E', 50)  # Profile
        sync_ws.set_column('F:F', 50)  # Source Path
        sync_ws.set_column('G:G', 12)  # Offset
        sync_ws.set_column('H:H', 8)   # Seq
        sync_ws.set_column('I:I', 8)   # State
        sync_ws.set_column('J:J', 12)  # File Type
        sync_ws.set_column('K:K', 16)  # Sync State
        sync_ws.set_column('L:L', 60)  # Refers To

        # Start at the row after the headers, and begin writing out the items in parsed_sync_data
        row_number = 2
        for item in self.parsed_sync_data:
            try:
                if item.row_type:
                    sync_ws.write_string(row_number, 0, item.row_type, black_type_format)
                    sync_ws.write_string(row_number, 1, item.key, black_field_format)
                    sync_ws.write_string(row_number, 2, item.value, black_value_format)
                    sync_ws.write(row_number, 3, item.interpretation, black_value_format)
                    sync_ws.write(row_number, 4, item.profile, black_value_format)
                    sync_ws.write(row_number, 5, (profile_relative_path(item.source_path, item.profile) or ''), black_value_format)
                    # Rows read from a SQLite or JSON file (sync metadata outside Sync Data) have no
                    # LevelDB fields; write() leaves those cells blank where write_number() would raise
                    sync_ws.write(row_number, 6, item.offset, black_value_format)
                    sync_ws.write(row_number, 7, item.seq, black_value_format)
                    sync_ws.write(row_number, 8, item.state, black_value_format)
                    sync_ws.write(row_number, 9, item.file_type, black_value_format)
                    sync_ws.write(row_number, 10, item.sync_state, black_value_format)
                    sync_ws.write(row_number, 11, item.refers_to, black_value_format)

            except Exception as e:
                log.error(f'Failed to write row to XLSX: {e}')

            row_number += 1

        # Formatting
        sync_ws.freeze_panes(2, 0)  # Freeze top row
        sync_ws.autofilter(1, 0, row_number, 11)  # Add autofilter

        def render_cell(value):
            """Render a presentation value that xlsxwriter's write() can't take directly.

            write() handles scalars only, and some preference values are dicts or lists
            (e.g. a policy object). Those used to raise and, because the whole sheet was
            built inside one try/except, cost every remaining row on that sheet. Rendering
            them as JSON keeps the content instead of dropping it.
            """
            if isinstance(value, (dict, list)):
                return json.dumps(value, sort_keys=True, default=str)
            return value

        def write_presentation_sheet(d, sheet_label):
            """Render one plugin/preferences 'presentation' block as its own worksheet."""
            sheet_name = get_unique_sheet_name(d['presentation']['title'])
            p = RolloverWorksheet(workbook, sheet_name, get_unique_sheet_name)
            title = d['presentation']['title']
            if 'version' in d['presentation']:
                title += f" (v{d['presentation']['version']})"
            p.merge_range(0, 0, 0, len(d['presentation']['columns']) - 1,
                          f"Hindsight Internet History Forensics (v{__version__}) - {title}",
                          title_header_format)
            for counter, column in enumerate(d['presentation']['columns']):
                p.write(1, counter, column['display_name'], header_format)
                if 'display_width' in column:
                    p.set_column(counter, counter, column['display_width'])

            for row_count, row in enumerate(d['data'], start=2):
                # Caught per row, so one unrenderable value costs that row rather than
                # silently truncating the sheet at that point.
                try:
                    for column_count, column in enumerate(d['presentation']['columns']):
                        value = row[column['data_name']] if isinstance(row, dict) \
                            else row.__dict__[column['data_name']]
                        p.write(row_count, column_count, render_cell(value), black_type_format)
                except Exception as e:
                    log.warning(f'Failed to write row to {sheet_label} sheet "{sheet_name}": {e}')

            # Formatting
            p.freeze_panes(2, 0)  # Freeze top row
            p.autofilter(1, 0, len(d['data']) + 2, len(d['presentation']['columns']) - 1)  # Add autofilter

        for item in self.__dict__:
            # self.__dict__ holds every session attribute; only plugin result blocks have
            # the {'presentation': ..., 'data': ...} shape. Select those explicitly rather
            # than letting a bare except double as the type filter -- that swallowed real
            # write failures too, and a whole sheet could vanish with nothing logged.
            candidate = self.__dict__[item]
            if not isinstance(candidate, dict) \
                    or not candidate.get('presentation') or not candidate.get('data'):
                continue
            try:
                write_presentation_sheet(candidate, 'plugin')
            except Exception as e:
                log.warning(f'Exception occurred while writing plugin page {item}: {e}')

        for item in self.__dict__.get('preferences'):
            try:
                if item['presentation'] and item['data']:
                    write_presentation_sheet(item, 'Preferences')
            except Exception as e:
                log.warning(f"Exception occurred while writing Preferences page: {e}")

        #########################################
        # Session Reconstruction worksheet
        #########################################
        if hasattr(self, 'session_structures') and self.session_structures:
            try:
                sess_ws = RolloverWorksheet(workbook, get_unique_sheet_name('Sessions'), get_unique_sheet_name)

                # Title bar
                sess_ws.merge_range('A1:I1', f'Hindsight Internet History Forensics (v{__version__})'
                                    ' - Sessions', title_header_format)

                # Column headers
                sess_ws.write(1, 0, 'Window', header_format)
                sess_ws.write(1, 1, 'Tab Index', header_format)
                sess_ws.write(1, 2, 'Tab ID', header_format)
                sess_ws.write(1, 3, 'Nav Index', header_format)
                sess_ws.write(1, 4, 'URL', header_format)
                sess_ws.write(1, 5, 'Title', header_format)
                sess_ws.write(1, 6, 'Properties', header_format)
                sess_ws.write(1, 7, 'Tab Group', header_format)
                sess_ws.write(1, 8, 'Profile', header_format)

                # Column widths
                sess_ws.set_column('A:A', 4)   # Window (merged headers; data column is empty)
                sess_ws.set_column('B:B', 10)  # Tab Index
                sess_ws.set_column('C:C', 12)  # Tab ID
                sess_ws.set_column('D:D', 10)  # Nav Index
                sess_ws.set_column('E:E', 70)  # URL
                sess_ws.set_column('F:F', 40)  # Title
                sess_ws.set_column('G:G', 30)  # Properties
                sess_ws.set_column('H:H', 20)  # Tab Group
                sess_ws.set_column('I:I', 60)  # Profile

                window_header_format = workbook.add_format({
                    'font_color': 'white', 'bg_color': '#595959', 'bold': True})
                selected_tab_format = workbook.add_format({
                    'font_color': 'black', 'bg_color': '#E7E6E6', 'bold': True})
                selected_tab_num_format = workbook.add_format({
                    'font_color': 'black', 'bg_color': '#E7E6E6', 'bold': True, 'align': 'right'})
                pinned_format = workbook.add_format({
                    'font_color': '#595959', 'italic': True})
                pinned_num_format = workbook.add_format({
                    'font_color': '#595959', 'italic': True, 'align': 'right'})
                tab_num_format = workbook.add_format({'align': 'right'})
                nav_history_format = workbook.add_format({
                    'font_color': 'gray', 'indent': 2})
                nav_history_num_format = workbook.add_format({
                    'font_color': 'gray', 'align': 'right'})
                nav_current_format = workbook.add_format({
                    'font_color': 'black', 'indent': 2, 'bold': True})
                nav_current_num_format = workbook.add_format({
                    'font_color': 'black', 'bold': True, 'align': 'right'})

                row_number = 2
                for session in self.session_structures:
                    windows = session.get('windows', {})
                    tabs = session.get('tabs', {})
                    tab_groups = session.get('tab_groups', {})
                    active_window = session.get('active_window')
                    tab_current_urls = session.get('tab_current_urls', {})
                    tab_nav_stacks = session.get('tab_nav_stacks', {})
                    closed_tabs = session.get('closed_tabs', {})
                    profile = session.get('profile', '')

                    # Sort windows: active first, then by ID
                    sorted_windows = sorted(windows.items(),
                                            key=lambda x: (x[0] != active_window, x[0]))

                    for window_id, win in sorted_windows:
                        # Window header row
                        win_type = win.get('type', '?')
                        win_state = win.get('show_state', '?')
                        win_bounds = win.get('bounds', '')
                        active_str = ' [Active]' if window_id == active_window and not win.get('closed') else ''
                        if win.get('closed'):
                            closed_str = (f' [Closed {friendly_date(win["closed_at"])}]' if win.get('closed_at')
                                          else ' [Closed]')
                        else:
                            closed_str = ' [All tabs closed]' if self.only_closed_tabs(window_id, tabs) else ''
                        app_name = f' - {win["app_name"]}' if win.get('app_name') else ''
                        window_desc = f'Window {window_id}: {win_type}{app_name} | {win_state} | {win_bounds}{active_str}{closed_str}'
                        if session.get('source_file'):
                            window_desc += f' | {session["source_file"]}'

                        sess_ws.merge_range(row_number, 0, row_number, 8, window_desc, window_header_format)
                        row_number += 1

                        # Get tabs in this window, sorted by index
                        # Closed tabs are kept in the structure for their timeline rows, but
                        # are no longer in the window.
                        window_tabs = [(tid, t) for tid, t in tabs.items()
                                       if t.get('window_id') == window_id and not t.get('closed')]
                        window_tabs.sort(key=lambda x: x[1].get('index', 999))
                        selected_tab_index = win.get('selected_tab_index')

                        for tab_id, tab in window_tabs:
                            tab_index = tab.get('index', '')
                            is_selected = tab_index == selected_tab_index
                            is_pinned = tab.get('pinned', False)
                            fmt = selected_tab_format if is_selected else (pinned_format if is_pinned else black_type_format)
                            num_fmt = (selected_tab_num_format if is_selected
                                       else (pinned_num_format if is_pinned else tab_num_format))

                            # Get the current URL for this tab
                            url, title = tab_current_urls.get(tab_id, ('', ''))
                            sel_nav = tab.get('selected_nav_index', '')

                            # Properties
                            props = []
                            if is_selected:
                                props.append('Selected')
                            if is_pinned:
                                props.append('Pinned')
                            if tab.get('extension_app_id'):
                                props.append(f'Ext: {tab["extension_app_id"]}')
                            if tab.get('user_agent_override'):
                                props.append('UA Override')
                            props_str = ', '.join(props)

                            # Tab group
                            group_str = ''
                            gt = tab.get('group_token')
                            if gt and gt in tab_groups:
                                group_str = tab_groups[gt].get('title', '')

                            # Write the tab's current page row
                            sess_ws.write(row_number, 0, '', fmt)
                            sess_ws.write(row_number, 1, tab_index, num_fmt)
                            sess_ws.write(row_number, 2, tab_id, num_fmt)
                            sess_ws.write(row_number, 3, sel_nav, num_fmt)
                            sess_ws.write_string(row_number, 4, url[:500] if url else '', fmt)
                            sess_ws.write_string(row_number, 5, title[:200] if title else '', fmt)
                            sess_ws.write_string(row_number, 6, props_str, fmt)
                            sess_ws.write_string(row_number, 7, group_str, fmt)
                            sess_ws.write_string(row_number, 8, profile, fmt)
                            row_number += 1

                            # Write back/forward navigation stack as sub-rows
                            nav_stack = tab_nav_stacks.get(tab_id, {})
                            if len(nav_stack) > 1:
                                for nav_idx in sorted(nav_stack.keys()):
                                    nav_url, nav_title, _ = nav_stack[nav_idx]
                                    is_current = (nav_idx == sel_nav)
                                    nav_fmt = nav_current_format if is_current else nav_history_format
                                    nav_num_fmt = nav_current_num_format if is_current else nav_history_num_format
                                    current_marker = '<< current' if is_current else ''
                                    sess_ws.write(row_number, 3, nav_idx, nav_num_fmt)
                                    sess_ws.write_string(row_number, 4, nav_url[:500] if nav_url else '', nav_fmt)
                                    sess_ws.write_string(row_number, 5, nav_title[:200] if nav_title else '', nav_fmt)
                                    sess_ws.write_string(row_number, 6, current_marker, nav_fmt)
                                    row_number += 1

                        # The window's closed tabs, after its open ones: when each closed,
                        # the page it was showing then, and the rest of its history, which
                        # the Timeline leaves out (one row per closed tab there).
                        window_closed = sorted(
                            ((tid, t) for tid, t in closed_tabs.items()
                             if t.get('window_id') == window_id),
                            key=lambda x: (x[1].get('closed_at') is None,
                                           utc_instant(x[1].get('closed_at')) or 0, x[0]))
                        for tab_id, tab in window_closed:
                            url, title = tab_current_urls.get(tab_id, ('', ''))
                            sel_nav = tab.get('selected_nav_index', '')
                            closed_at = tab.get('closed_at')
                            props = (f'Closed {friendly_date(closed_at)}' if closed_at
                                     else 'Closed (no time saved)')
                            if tab.get('pinned'):
                                props += ', Pinned'
                            if tab.get('sources'):
                                props += f'; seen in: {", ".join(tab["sources"])}'
                            sess_ws.write(row_number, 0, '', black_type_format)
                            sess_ws.write(row_number, 1, '', tab_num_format)
                            sess_ws.write(row_number, 2, tab_id, tab_num_format)
                            sess_ws.write(row_number, 3, sel_nav, tab_num_format)
                            sess_ws.write_string(row_number, 4, url or '', black_type_format)
                            sess_ws.write_string(row_number, 5, title or '', black_type_format)
                            sess_ws.write_string(row_number, 6, props, black_type_format)
                            sess_ws.write_string(row_number, 7, '', black_type_format)
                            sess_ws.write_string(row_number, 8, profile, black_type_format)
                            row_number += 1

                            nav_stack = tab_nav_stacks.get(tab_id, {})
                            if len(nav_stack) > 1:
                                for nav_idx in sorted(nav_stack.keys()):
                                    nav_url, nav_title, _ = nav_stack[nav_idx]
                                    is_current = (nav_idx == sel_nav)
                                    nav_fmt = nav_current_format if is_current else nav_history_format
                                    nav_num_fmt = nav_current_num_format if is_current else nav_history_num_format
                                    sess_ws.write(row_number, 3, nav_idx, nav_num_fmt)
                                    sess_ws.write_string(row_number, 4, nav_url or '', nav_fmt)
                                    sess_ws.write_string(row_number, 5, nav_title or '', nav_fmt)
                                    sess_ws.write_string(row_number, 6, '<< when closed' if is_current else '', nav_fmt)
                                    row_number += 1

                        row_number += 1  # blank row between windows

                # Formatting
                sess_ws.freeze_panes(2, 0)
                sess_ws.autofilter(1, 0, row_number, 8)  # Add autofilter

            except Exception as e:
                log.warning(f"Exception occurred while writing Sessions page: {e}")

        #########################################
        # Extensions worksheet (nested)
        #########################################
        installed_extensions = getattr(self, 'installed_extensions', None)
        if installed_extensions and installed_extensions.get('data'):
            try:
                ext_ws = RolloverWorksheet(workbook, get_unique_sheet_name('Extensions'), get_unique_sheet_name)

                # Title bar
                ext_ws.merge_range('A1:H1', f'Hindsight Internet History Forensics (v{__version__})'
                                   ' - Extensions', title_header_format)

                # Column headers
                ext_ws.write(1, 0, 'Extension', header_format)
                ext_ws.write(1, 1, 'Type', header_format)
                ext_ws.write(1, 2, 'Matches / Host / Permissions', header_format)
                ext_ws.write(1, 3, 'run_at', header_format)
                ext_ws.write(1, 4, 'all_frames', header_format)
                ext_ws.write(1, 5, 'world', header_format)
                ext_ws.write(1, 6, 'JS / CSS', header_format)
                ext_ws.write(1, 7, 'Profile', header_format)

                # Column widths
                ext_ws.set_column('A:A', 22)  # Extension (merged headers; data column is empty)
                ext_ws.set_column('B:B', 30)  # Type
                ext_ws.set_column('C:C', 55)  # Matches / Host
                ext_ws.set_column('D:D', 16)  # run_at
                ext_ws.set_column('E:E', 10)  # all_frames
                ext_ws.set_column('F:F', 10)  # world
                ext_ws.set_column('G:G', 50)  # JS / CSS
                ext_ws.set_column('H:H', 60)  # Profile

                ext_header_format = workbook.add_format({
                    'font_color': 'white', 'bg_color': '#595959', 'bold': True})
                cs_format = workbook.add_format({'font_color': 'black', 'align': 'left'})
                cs_center_format = workbook.add_format({'font_color': 'black', 'align': 'center'})
                # Dynamically-registered scripts get a distinct color to set them apart from
                # the statically-declared manifest content scripts.
                dyn_format = workbook.add_format({'font_color': '#7030A0', 'align': 'left'})
                dyn_center_format = workbook.add_format({'font_color': '#7030A0', 'align': 'center'})
                # Recovered (superseded / deleted) dynamic scripts: red + italic.
                rec_format = workbook.add_format({'font_color': '#C00000', 'italic': True, 'align': 'left'})
                rec_center_format = workbook.add_format({'font_color': '#C00000', 'italic': True, 'align': 'center'})
                host_format = workbook.add_format({'font_color': '#1F6FB2', 'align': 'left'})
                none_format = workbook.add_format({'font_color': 'gray', 'italic': True})

                def fmt_date(ts):
                    return friendly_date(ts) if ts else ''

                def fmt_patterns(patterns, cap=12):
                    """Join match patterns; cap very long lists (dynamic adblock scripts can
                    have hundreds) so cells stay readable while noting the true total."""
                    patterns = patterns or []
                    if len(patterns) > cap:
                        return ', '.join(patterns[:cap]) + f'  (+{len(patterns) - cap} more, {len(patterns)} total)'
                    return ', '.join(patterns)

                row_number = 2

                def write_script_row(label, cs, fmt, center_fmt):
                    nonlocal row_number
                    matches = fmt_patterns(cs.get('matches'))
                    excludes = cs.get('exclude_matches') or []
                    if excludes:
                        matches += f'  (excludes: {fmt_patterns(excludes)})'
                    js = cs.get('js') or []
                    css = cs.get('css') or []
                    js_css = ', '.join(js)
                    if css:
                        js_css = (js_css + ' | ' if js_css else '') + 'css: ' + ', '.join(css)
                    all_frames = cs.get('all_frames')
                    all_frames_str = '' if all_frames is None else ('true' if all_frames else 'false')
                    # Surface the dynamic script id in the JS column for traceability.
                    if cs.get('id') and label != 'content script':
                        js_css = f'[{cs["id"]}] {js_css}' if js_css else f'[{cs["id"]}]'

                    ext_ws.write(row_number, 0, '', fmt)
                    ext_ws.write_string(row_number, 1, label, fmt)
                    ext_ws.write_string(row_number, 2, matches, fmt)
                    ext_ws.write_string(row_number, 3, cs.get('run_at', '') or '', fmt)
                    ext_ws.write_string(row_number, 4, all_frames_str, center_fmt)
                    ext_ws.write_string(row_number, 5, cs.get('world', '') or '', center_fmt)
                    ext_ws.write_string(row_number, 6, js_css, fmt)
                    ext_ws.write_string(row_number, 7, profile, fmt)
                    row_number += 1

                for ext in installed_extensions['data']:
                    # Parent (extension) header row, full width
                    ext_id = getattr(ext, 'ext_id', '')
                    unpacked_path = getattr(ext, 'path', None)
                    name = getattr(ext, 'name', None)
                    if not name:
                        # Unpacked extensions cache no manifest in Secure Prefs (only a
                        # source 'path'), so the name often isn't recoverable here — fold
                        # the path into the notation so the lead travels with the row.
                        name = f'<unpacked - {unpacked_path}>' if unpacked_path else ext_id
                    parts = [f'{name} ({ext_id})']
                    if getattr(ext, 'version', None):
                        parts.append(f'Version: {ext.version}')
                    if getattr(ext, 'state', None):
                        parts.append(f'State: {ext.state}')
                    # 'source' = which artifacts the extension was found in (presence),
                    # distinct from 'location' = how/where Chrome installed it.
                    parts.append(f'Found in: {getattr(ext, "source", "Unknown")}')
                    if getattr(ext, 'location', None):
                        parts.append(f'Install source: {ext.location}')
                    if unpacked_path:
                        parts.append(f'Unpacked path: {unpacked_path}')
                    if getattr(ext, 'from_webstore', None):
                        parts.append('From Web Store')
                    if getattr(ext, 'was_installed_by_default', None):
                        parts.append('Default-installed')
                    # Firefox only: addon signing, from extensions.json signedState.
                    if getattr(ext, 'signed_state', None):
                        parts.append(f'Signing: {ext.signed_state}')
                    if getattr(ext, 'install_time', None):
                        event = getattr(ext, 'install_time_event', None) or 'installed'
                        parts.append(f'{event.capitalize()}: {fmt_date(ext.install_time)}')
                    if getattr(ext, 'update_time', None):
                        parts.append(f'Updated: {fmt_date(ext.update_time)}')
                    ext_ws.merge_range(row_number, 0, row_number, 7, ' | '.join(parts), ext_header_format)
                    row_number += 1

                    profile = getattr(ext, 'profile', '') or ''
                    wrote_child = False

                    # 0) Manifest-declared permissions (API + host patterns). Chrome stores
                    #    the parsed manifest list; Firefox stores a JSON-string summary.
                    perms = getattr(ext, 'permissions', None)
                    if isinstance(perms, str):
                        perms_str = '' if perms in ('None', '[]') else perms
                    elif perms:
                        perms_str = fmt_patterns([str(p) for p in perms])
                    else:
                        perms_str = ''
                    if perms_str:
                        ext_ws.write(row_number, 0, '', cs_format)
                        ext_ws.write_string(row_number, 1, 'permissions', cs_format)
                        ext_ws.write_string(row_number, 2, perms_str, cs_format)
                        ext_ws.write_string(row_number, 7, profile, cs_format)
                        row_number += 1
                        wrote_child = True

                    # 1) Current capability: manifest content scripts, then live dynamically
                    #    registered scripts (chrome.scripting / chrome.userScripts).
                    for cs in (getattr(ext, 'content_scripts', None) or []):
                        if isinstance(cs, dict):
                            write_script_row('content script', cs, cs_format, cs_center_format)
                            wrote_child = True
                    for cs in (getattr(ext, 'dynamic_scripts', None) or []):
                        if not isinstance(cs, dict):
                            continue
                        label = 'user script' if cs.get('kind') == 'USER_SCRIPT' else 'dynamic content script'
                        write_script_row(label, cs, dyn_format, dyn_center_format)
                        wrote_child = True

                    # 2) Current effective capability from Secure Preferences: API
                    #    permissions, scriptable hosts (content script injection), and
                    #    explicit hosts (cross-origin fetch/XHR access).
                    for label, values in (
                            ('api (granted)', getattr(ext, 'granted_api', None)),
                            ('api (withheld)', getattr(ext, 'withholding_api', None)),
                            ('api (runtime grant)', getattr(ext, 'runtime_granted_api', None)),
                            ('scriptable host (granted)', getattr(ext, 'granted_scriptable_host', None)),
                            ('scriptable host (withheld)', getattr(ext, 'withholding_scriptable_host', None)),
                            ('scriptable host (runtime grant)', getattr(ext, 'runtime_granted_scriptable_host', None)),
                            ('explicit host (granted)', getattr(ext, 'granted_explicit_host', None)),
                            ('explicit host (withheld)', getattr(ext, 'withholding_explicit_host', None)),
                            ('explicit host (runtime grant)', getattr(ext, 'runtime_granted_explicit_host', None))):
                        if not values:
                            continue
                        ext_ws.write(row_number, 0, '', host_format)
                        ext_ws.write_string(row_number, 1, label, host_format)
                        ext_ws.write_string(row_number, 2, fmt_patterns([str(x) for x in values]), host_format)
                        ext_ws.write_string(row_number, 7, profile, host_format)
                        row_number += 1
                        wrote_child = True

                    # 3) Historical: dynamic scripts recovered from superseded / deleted
                    #    records, no longer live -- shown last so each block reads
                    #    "current, then historical".
                    for cs in (getattr(ext, 'historical_dynamic_scripts', None) or []):
                        if not isinstance(cs, dict):
                            continue
                        base = 'user script' if cs.get('kind') == 'USER_SCRIPT' else 'dynamic content script'
                        tag = 'recovered, deleted' if cs.get('recovered_state') == 'Deleted' else 'recovered'
                        if cs.get('partial'):
                            tag += ', partial'
                        write_script_row(f'{base} ({tag})', cs, rec_format, rec_center_format)
                        wrote_child = True

                    # What the parser for this browser never reads. Written even when
                    # there are rows above, and instead of the placeholder below, which
                    # would say there are no content scripts when nobody looked.
                    not_parsed = getattr(ext, 'not_parsed', None)
                    if not_parsed:
                        ext_ws.write(row_number, 0, '', none_format)
                        ext_ws.write_string(row_number, 1, 'not parsed by Hindsight', none_format)
                        ext_ws.write_string(row_number, 2, ', '.join(not_parsed), none_format)
                        ext_ws.write_string(row_number, 7, profile, none_format)
                        row_number += 1
                    elif not wrote_child:
                        ext_ws.write(row_number, 0, '', none_format)
                        ext_ws.write_string(row_number, 1, '(no declarative content scripts)', none_format)
                        ext_ws.write_string(row_number, 7, profile, none_format)
                        row_number += 1

                    row_number += 1  # blank row between extensions

                # Formatting
                ext_ws.freeze_panes(2, 0)
                ext_ws.autofilter(1, 0, row_number, 7)  # Add autofilter

            except Exception as e:
                log.warning(f"Exception occurred while writing Extensions page: {e}")

        # Reorder worksheet tabs. Sheets are built in a different order than we want them
        # presented, so sort the worksheet list by a desired-order key just before writing.
        # Stable sort preserves insertion order within a group (e.g. multiple per-profile
        # Preferences/Sessions sheets) and sends any unlisted sheet to the end.
        def _tab_order(ws):
            # A continuation such as "Storage (2)" sorts with the sheet it continues.
            name = re.sub(r' \(\d+\)$', '', ws.name)
            if name == 'Timeline':
                return 0
            if name.startswith('Sessions'):
                return 1
            if name == 'Storage':
                return 2
            if name.startswith('Preferences'):
                return 3
            if name == 'Sync Data':
                return 4
            if name.startswith('Extensions'):
                return 5
            if name == 'Extension Data':
                return 6
            if name == 'Service Workers':
                return 7
            return 8
        try:
            workbook.worksheets_objs.sort(key=_tab_order)
        except Exception as e:
            log.warning(f"Could not reorder worksheet tabs: {e}")

        workbook.close()

    def generate_sqlite(self, output_file_path='.temp_db'):

        output_db = sqlite3.connect(output_file_path)
        output_db.text_factory = lambda x: str(x, 'utf-8', 'ignore')

        with output_db:
            c = output_db.cursor()
            c.execute(
                'CREATE TABLE timeline(type TEXT, timestamp TEXT, url TEXT, title TEXT, value TEXT, '
                'interpretation TEXT, profile TEXT, source_item TEXT, visit_source TEXT, '
                'visit_id INT, from_visit INT, opener_visit INT, '
                'visit_duration TEXT, visit_count INT, typed_count INT, url_hidden INT, transition TEXT, '
                'interrupt_reason TEXT, danger_type TEXT, opened INT, etag TEXT, last_modified TEXT, http_headers TEXT, '
                # `hash` is the download hash Chrome recorded; body_sha256 is computed by
                # Hindsight over the cached bytes. Separate columns because separate
                # provenance: one is evidence, the other is a measurement of it.
                'mime_type TEXT, referrer TEXT, tab_url TEXT, download_source TEXT, hash TEXT, guid TEXT, '
                'body_sha256 TEXT, '
                # Decoded from `etag` by Hindsight (see pyhindsight/lib/etag.py); appended
                # rather than placed beside it so existing column positions are unchanged.
                'etag_format TEXT, etag_modified TEXT, etag_size INT, etag_notes TEXT, '
                # The tab and window a visit (from context_annotations) or session row
                # belongs to, appended for the same reason. TEXT because Firefox's are
                # labels Hindsight assigns ('w0', 'w0.t1') where Chrome's are numbers.
                # session_id is the session row's own tab (or, for a window event, window).
                'tab_id TEXT, window_id TEXT, session_id TEXT, '
                # The state of the record's sync metadata (see Chrome.sync_entity_state).
                'sync_state TEXT)')

            # The windows open when the browser last saved its session, and their tabs in
            # order: the structure behind the Sessions sheet, matching the JSONL
            # :session:window records. window_id matches the timeline's window_id.
            c.execute(
                'CREATE TABLE session_windows(profile TEXT, browser TEXT, window_id TEXT, timestamp TEXT, '
                'window_type TEXT, window_state TEXT, x INT, y INT, width INT, height INT, app_name TEXT, '
                'active BOOL, selected_tab_index INT, tab_count INT, '
                # 1 for a window the browser recorded closing, and when.
                'closed BOOL, closed_at TEXT, '
                # The session file, for the older Chromes whose IDs start again in each one.
                # Join on it as well as the profile and window ID.
                'source_item TEXT)')
            c.execute(
                'CREATE TABLE session_tabs(profile TEXT, window_id TEXT, tab_id TEXT, tab_index INT, '
                'selected BOOL, pinned BOOL, tab_group TEXT, extension_app_id TEXT, user_agent_override TEXT, '
                'selected_nav_index INT, navigation_count INT, url TEXT, title TEXT, '
                # 1 for a closed tab, 0 for an open one. closed_at can't say which, since it
                # is NULL for a closed tab saved without a close time.
                'closed BOOL, '
                # Set only for a closed tab: when it closed, and its history as JSON
                # ([{nav_index, url, title}]), which the timeline leaves out.
                'closed_at TEXT, navigation TEXT, source_item TEXT)')

            c.execute(
                'CREATE TABLE storage(type TEXT, origin TEXT, key TEXT, value TEXT, '
                'modification_time TEXT, interpretation TEXT, profile TEXT, source_path TEXT, '
                'database TEXT, object_store TEXT, key_type TEXT, key_raw TEXT, '
                'seq INT, state INT, state_friendly TEXT, file_exists BOOL, file_size INT, '
                'magic_results TEXT, file_sha256 TEXT, '
                # Appended, like the other late columns, so positions are unchanged.
                # Filled after the inserts; see source_item_tables below.
                'source_item TEXT)')

            # Service Worker records get their own table, as they get their own XLSX sheet.
            # In `storage` their registration, resource, script and cache fields could only
            # be packed into `value`. After the columns every table shares, each column is
            # named for an item attribute, which is also the record's JSONL key, so a SQL
            # query and a JSONL filter use the same field names. One row per item; a column
            # that does not apply to a record's type is NULL.
            service_worker_columns = (
                ('scope_url', 'TEXT'), ('script_url', 'TEXT'), ('url', 'TEXT'),
                ('request_url', 'TEXT'), ('final_url', 'TEXT'), ('storage_key', 'TEXT'),
                ('origin_hash', 'TEXT'), ('registration_id', 'INT'), ('version_id', 'INT'),
                ('resource_id', 'INT'), ('resource_state', 'TEXT'), ('is_active', 'BOOL'),
                ('has_fetch_handler', 'BOOL'), ('script_type', 'TEXT'), ('update_via_cache', 'TEXT'),
                ('navigation_preload_enabled', 'BOOL'), ('navigation_preload_header', 'TEXT'),
                ('resources_total_size_bytes', 'INT'), ('http_status', 'TEXT'), ('content_type', 'TEXT'),
                ('request_method', 'TEXT'), ('response_status', 'INT'), ('response_status_text', 'TEXT'),
                ('response_type', 'TEXT'), ('response_mime_type', 'TEXT'), ('size_bytes', 'INT'),
                ('sha256_checksum', 'TEXT'), ('body_size', 'INT'), ('body_sha256', 'TEXT'),
                ('body_sha256_match', 'BOOL'), ('cache_name', 'TEXT'), ('cache_uuid', 'TEXT'),
                ('user_data_key', 'TEXT'), ('subsystem', 'TEXT'), ('raw_value_size', 'INT'),
                ('script_response_time', 'TEXT'), ('response_time', 'TEXT'), ('request_time', 'TEXT'),
                ('entry_time', 'TEXT'), ('event_time', 'TEXT'), ('source_file', 'TEXT'),
            )
            service_worker_time_columns = {
                'script_response_time', 'response_time', 'request_time', 'entry_time', 'event_time'}
            service_worker_shared_columns = (
                'type, origin, key, value, modification_time, interpretation, profile, source_path, '
                'seq, state, state_friendly')
            c.execute(
                'CREATE TABLE service_workers(type TEXT, origin TEXT, key TEXT, value TEXT, '
                'modification_time TEXT, interpretation TEXT, profile TEXT, source_path TEXT, '
                'seq INT, state INT, state_friendly TEXT, '
                + ', '.join(f'{name} {sql_type}' for name, sql_type in service_worker_columns)
                + ', source_item TEXT)')
            service_worker_insert = (
                f'INSERT INTO service_workers ({service_worker_shared_columns}, '
                + ', '.join(name for name, _ in service_worker_columns) + ') VALUES ('
                + ', '.join(['?'] * (11 + len(service_worker_columns))) + ')')

            c.execute(
                'CREATE TABLE installed_extensions(name TEXT, description TEXT, version TEXT, ext_id TEXT, '
                'profile TEXT, permissions TEXT, manifest TEXT, not_parsed TEXT)')

            c.execute(
                'CREATE TABLE extension_data(type TEXT, name TEXT, extension_id TEXT, key TEXT, value TEXT, '
                'interpretation TEXT, profile TEXT, source_path TEXT, offset INT, seq INT, state INT, '
                'state_friendly TEXT, was_compressed BOOL, source_item TEXT)')

            # One row describing the run that made this file (#422). Without it a SQLite
            # file could not say what produced it or how to read it; XLSX names the
            # timezone in its column headers and JSONL in every value. `timezone` is the
            # zone the run was given (-z), named as the XLSX headers name it; every
            # timestamp also carries its own offset. run_started is in UTC.
            c.execute(
                'CREATE TABLE run_metadata(hindsight_version TEXT, run_started TEXT, '
                'timezone TEXT, input_path TEXT)')
            # getattr: a session built without run(), as a caller writing output for
            # records it made itself does, may have none of these.
            run_started = getattr(self, 'run_started', None)
            run_timezone = getattr(self, 'timezone', None)
            if hasattr(self, 'run_input_path'):
                # The path as run() resolved it (see there).
                input_path = self.run_input_path
            else:
                # Never ran: the best available is the path resolved now.
                input_path = getattr(self, 'input_path', None)
                input_path = normalize_profile_path(input_path) if input_path else None
            c.execute(
                'INSERT INTO run_metadata (hindsight_version, run_started, timezone, input_path) '
                'VALUES (?, ?, ?, ?)',
                (__version__, run_started.isoformat() if run_started else None,
                 str(run_timezone) if run_timezone is not None else None,
                 input_path))

            c.execute(
                'CREATE TABLE sync_data(type TEXT, key TEXT, value TEXT, interpretation TEXT, profile TEXT, '
                'source_path TEXT, offset INT, seq INT, state INT, state_friendly TEXT, file_type TEXT, '
                'source_item TEXT, sync_state TEXT, refers_to TEXT)')

            c.execute(
                'CREATE TABLE preferences(group_name TEXT, name TEXT, value TEXT, description TEXT, title TEXT)')

            def state_to_int(state_value):
                if state_value is None:
                    return None
                return 0 if state_value == 'Deleted' else 1

            def preference_field(pref_item, field_name):
                if isinstance(pref_item, dict):
                    return pref_item.get(field_name)
                return getattr(pref_item, field_name, None)

            def preference_cell(value):
                # Some preference values are dicts or lists (an account's
                # accountcapability_overrides, a policy object), which sqlite3 cannot bind:
                # one used to fail the whole SQLite output. Stored as JSON, as the
                # Preferences sheet renders them.
                if isinstance(value, (dict, list)):
                    return json.dumps(value, sort_keys=True, default=str)
                return value

            def is_empty(value):
                return value is None or value == ''

            def sql_date(value):
                """Normalize a date column value: absent becomes NULL, never ''.

                SQL treats the two very differently. '' sorts before every real date, so
                it is silently swept into any `timestamp < ...` range query, and MIN()
                and COUNT(column) count it as a value -- MIN() over a table with any ''
                returns '' rather than the earliest event. NULL is excluded from
                comparisons and aggregates, which is what a query against this table is
                expecting, and it lets a consumer say ORDER BY ... NULLS LAST.

                A datetime is written as ISO 8601 with its UTC offset, the same string
                JSONL writes for it, with as many fraction digits as its source has
                (#422). It used to be local time in the run's timezone with no offset,
                and nothing in the file said which zone that was. SQLite's own date
                functions read the offset, so datetime(timestamp) or
                unixepoch(timestamp, 'subsec') compare instants correctly; the text
                alone sorts in local time, which is out of order only within the hour
                repeated when a DST zone falls back.

                Those functions keep less precision than the text does: datetime()
                keeps whole seconds and unixepoch(timestamp, 'subsec') keeps
                milliseconds, so two times less than a millisecond apart can compare
                equal. Where that matters, break the tie on the text:
                ORDER BY unixepoch(timestamp, 'subsec'), timestamp. The text is exact
                between two times with the same offset.

                Text, such as a Last-Modified header copied from a response, is stored
                as it is.
                """
                if value is None or value == '':
                    return None
                if isinstance(value, datetime.datetime):
                    return value.isoformat()
                return value

            def sql_time(value):
                """A record's timestamp for a date column. A raw number or numeric
                string is converted first, as the timeline's formatting always did."""
                if isinstance(value, (str, int)) and not isinstance(value, bool) and value != '':
                    value = to_datetime(value)
                return sql_date(value)

            def etag_columns(item):
                # Set by apply_etag_analysis; absent on items that never went through a run.
                return (getattr(item, 'etag_format', None),
                        sql_time(getattr(item, 'etag_modified', None)),
                        getattr(item, 'etag_size', None), getattr(item, 'etag_notes', None))

            unhandled_timeline = collections.Counter()
            for item in self.parsed_artifacts:
                # Firefox's 'url (from favicons)' rows are URLItems and take the next branch.
                if isinstance(item, Chrome.FaviconPageItem):
                    c.execute(
                        'INSERT INTO timeline (type, timestamp, url, value, interpretation, profile, source_item) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?)',
                        (item.row_type, sql_time(item.timestamp), item.url, item.value,
                         item.interpretation, item.profile, item.source_item))

                elif item.row_type.startswith('url'):
                    c.execute(
                        'INSERT INTO timeline (type, timestamp, url, title, interpretation, profile, source_item, '
                        'visit_source, visit_id, from_visit, opener_visit, visit_duration, visit_count, typed_count, '
                        'url_hidden, transition, tab_id, window_id, value) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        (item.row_type, sql_time(item.timestamp), item.url, item.name, item.interpretation,
                         item.profile, item.source_item, item.visit_source, item.visit_id, item.from_visit,
                         item.opener_visit, item.visit_duration, item.visit_count, item.typed_count, item.hidden,
                         item.transition_friendly, getattr(item, 'tab_id', None), getattr(item, 'window_id', None),
                         item.value))

                elif item.row_type.startswith('media'):
                    c.execute(
                        'INSERT INTO timeline (type, timestamp, url, title, value, interpretation, profile, source_item) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                        (item.row_type, sql_time(item.timestamp), item.url, item.title,
                         media_message(item), item.interpretation, item.profile, item.source_item))

                elif item.row_type.startswith('autofill'):
                    c.execute(
                        'INSERT INTO timeline (type, timestamp, title, value, interpretation, profile, source_item) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?)',
                        (item.row_type, sql_time(item.timestamp), item.name, item.value, item.interpretation,
                         item.profile, item.source_item))

                elif item.row_type.startswith('omnibox (prediction)'):
                    c.execute(
                        'INSERT INTO timeline (type, timestamp, url, title, value, interpretation, profile, source_item) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                        (item.row_type, sql_time(item.timestamp), item.url, item.name, item.value,
                         item.interpretation, item.profile, item.source_item))

                elif item.row_type.startswith('download'):
                    c.execute(
                        'INSERT INTO timeline (type, timestamp, url, title, value, interpretation, profile, source_item, '
                        'interrupt_reason, danger_type, opened, etag, last_modified, '
                        'mime_type, referrer, tab_url, download_source, hash, guid, http_headers, '
                        'etag_format, etag_modified, etag_size, etag_notes) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        (item.row_type, sql_time(item.timestamp), item.url, item.status_friendly, item.value,
                         item.interpretation, item.profile, item.source_item, item.interrupt_reason_friendly,
                         item.danger_type_friendly, item.opened, item.etag, sql_date(item.last_modified),
                         getattr(item, 'mime_type', None), getattr(item, 'referrer', None),
                         getattr(item, 'tab_url', None), getattr(item, 'download_source', None),
                         getattr(item, 'hash', None), getattr(item, 'guid', None),
                         str(item.request_headers) if getattr(item, 'request_headers', None) else None,
                         *etag_columns(item)))

                elif item.row_type.startswith('bookmark folder'):
                    c.execute(
                        'INSERT INTO timeline (type, timestamp, title, value, interpretation, profile, source_item) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?)',
                        (item.row_type, sql_time(item.timestamp), item.name, item.value,
                         item.interpretation, item.profile, item.source_item))

                elif item.row_type.startswith('bookmark'):
                    c.execute(
                        'INSERT INTO timeline (type, timestamp, url, title, value, interpretation, profile, source_item) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                        (item.row_type, sql_time(item.timestamp), item.url, item.name, item.value,
                         item.interpretation, item.profile, item.source_item))

                elif item.row_type.startswith(('top site', 'ntp custom link')):
                    c.execute(
                        'INSERT INTO timeline (type, timestamp, url, title, value, interpretation, profile, source_item) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                        (item.row_type, sql_time(item.timestamp), item.url, item.name, item.value,
                         item.interpretation, item.profile, item.source_item))

                elif item.row_type.startswith('cookie'):
                    c.execute(
                        'INSERT INTO timeline (type, timestamp, url, title, value, interpretation, profile, source_item) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                        (item.row_type, sql_time(item.timestamp), item.url, item.name, item.value,
                         item.interpretation, item.profile, item.source_item))

                elif item.row_type.startswith('local storage'):
                    c.execute(
                        'INSERT INTO timeline (type, timestamp, url, title, value, interpretation, profile, source_item) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                        (item.row_type, sql_time(item.timestamp), item.url, item.name, item.value,
                         item.interpretation, item.profile, item.source_item))

                elif item.row_type.startswith('cache'):
                    c.execute(
                        'INSERT INTO timeline (type, timestamp, url, title, value, interpretation, profile, source_item, '
                        'etag, last_modified, http_headers, body_sha256, '
                        'etag_format, etag_modified, etag_size, etag_notes)'
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        (item.row_type, sql_time(item.timestamp), item.url, item.data_summary,
                         item.locations, item.interpretation, item.profile, item.source_item,
                         item.etag, sql_date(item.last_modified), item.http_headers_str,
                         item.body_sha256, *etag_columns(item)))

                elif item.row_type.startswith('login'):
                    c.execute(
                        'INSERT INTO timeline (type, timestamp, url, title, value, interpretation, profile, source_item) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                        (item.row_type, sql_time(item.timestamp), item.url, item.name, item.value,
                         item.interpretation, item.profile, item.source_item))

                elif item.row_type.startswith('omnibox (shortcut)'):
                    c.execute(
                        'INSERT INTO timeline (type, timestamp, url, title, value, interpretation, profile, source_item, '
                        'transition) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        (item.row_type, sql_time(item.timestamp), item.url, item.name, item.value,
                         item.interpretation, item.profile, item.source_item, item.transition))

                elif item.row_type.startswith('session ('):
                    c.execute(
                        'INSERT INTO timeline (type, timestamp, url, title, value, interpretation, profile, source_item, '
                        'window_id, session_id) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        (item.row_type, sql_time(item.timestamp), item.url, item.name, item.value,
                         item.interpretation, item.profile, item.source_item,
                         getattr(item, 'window_id', None), getattr(item, 'session_id', None)))

                elif item.row_type.startswith(('preference', 'site setting', 'notification', 'session',
                                               'permission action', 'profile creation', 'extension')):
                    c.execute(
                        'INSERT INTO timeline (type, timestamp, url, title, value, interpretation, profile, source_item) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                        (item.row_type, sql_time(item.timestamp), item.url, item.name, item.value,
                         item.interpretation, item.profile, item.source_item))

                else:
                    # Previously fell through with no branch and no message, the way every
                    # Service Worker row used to go missing from the storage table. The
                    # else matters more than any one branch: it is what makes the next
                    # unhandled row_type a reported number rather than a silent absence.
                    unhandled_timeline[item.row_type] += 1
                    continue

                # Set on logins, bookmarks and visits that have sync metadata in their own file.
                # Each of those branches inserts one row, so lastrowid is this item's.
                if getattr(item, 'sync_state', None):
                    c.execute('UPDATE timeline SET sync_state = ? WHERE rowid = ?',
                              (item.sync_state, c.lastrowid))

            for row_type, count in unhandled_timeline.most_common():
                log.error(f'{count} "{row_type}" record(s) are MISSING from the SQLite '
                          f'timeline table; no INSERT branch handles that row_type')

            def service_worker_cell(name, value):
                # Times go through sql_date like every other date column. Anything else
                # sqlite3 cannot bind directly is stored as its text form rather than
                # failing the insert.
                if name in service_worker_time_columns or isinstance(value, datetime.datetime):
                    return sql_date(value)
                if value is None or isinstance(value, (str, int, float, bytes)):
                    return value
                return str(value)

            unhandled_storage = collections.Counter()
            for item in self.parsed_storage:
                if item.row_type.startswith('local'):
                    c.execute(
                        'INSERT INTO storage (type, origin, key, value, modification_time, '
                        'interpretation, profile, source_path, seq, state, state_friendly) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        (item.row_type, item.origin, item.key, item.value, sql_date(item.last_modified),
                         item.interpretation, item.profile, item.source_path, item.seq,
                         state_to_int(item.state), item.state))

                elif item.row_type.startswith('session'):
                    c.execute(
                        'INSERT INTO storage (type, origin, key, value, '
                        'interpretation, profile, source_path, seq, state, state_friendly) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        (item.row_type, item.origin, item.key, item.value, item.interpretation, item.profile,
                         item.source_path, item.seq, state_to_int(item.state), item.state))

                elif item.row_type.startswith('file system'):
                    c.execute(
                        'INSERT INTO storage (type, origin, key, value, modification_time, '
                        'interpretation, profile, source_path, seq, state, state_friendly, file_exists, file_size, '
                        'magic_results, file_sha256) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        (item.row_type, item.origin, item.key, item.value, sql_date(item.last_modified),
                         item.interpretation, item.profile, item.source_path, item.seq,
                         state_to_int(item.state), item.state,
                         item.file_exists, item.file_size, item.magic_results, item.file_sha256))

                elif item.row_type.startswith('service worker'):
                    # Written to service_workers, not storage; see that table's definition.
                    c.execute(
                        service_worker_insert,
                        (item.row_type, getattr(item, 'origin', None), item.key,
                         service_worker_cell('value', item.value),
                         sql_date(getattr(item, 'last_modified', None)),
                         getattr(item, 'interpretation', None), item.profile,
                         item.source_path, getattr(item, 'seq', None),
                         state_to_int(item.state), item.state,
                         *(service_worker_cell(name, getattr(item, name, None))
                           for name, _ in service_worker_columns)))

                elif item.row_type.startswith('indexed'):
                    c.execute(
                        'INSERT INTO storage (type, origin, key, value, '
                        'interpretation, profile, source_path, seq, state, state_friendly, database, '
                        'object_store, key_type, key_raw) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        (item.row_type, item.origin, item.key, item.value, item.interpretation, item.profile,
                         item.source_path, item.seq, state_to_int(item.state), item.state, item.database,
                         item.object_store, item.key_type, item.key_raw))

                else:
                    # Previously fell through with no branch and no message, which is
                    # how every Service Worker row went missing from this table.
                    unhandled_storage[item.row_type] += 1

            for row_type, count in unhandled_storage.most_common():
                log.error(f'{count} "{row_type}" record(s) are MISSING from the SQLite '
                          f'storage table; no INSERT branch handles that row_type')

            for item in self.parsed_extension_data:
                if item.row_type:
                    c.execute(
                        'INSERT INTO extension_data (type, name, extension_id, key, value, '
                        'interpretation, profile, source_path, offset, seq, state, state_friendly, was_compressed) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        (item.row_type, item.extension_name, item.extension_id, item.key, item.value,
                         item.interpretation, item.profile, item.source_path, item.offset, item.seq,
                         state_to_int(item.state), item.state, item.was_compressed))

            for item in self.parsed_sync_data:
                if item.row_type:
                    c.execute(
                        'INSERT INTO sync_data (type, key, value, interpretation, profile, source_path, '
                        'offset, seq, state, state_friendly, file_type, sync_state, refers_to) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        (item.row_type, item.key, item.value, item.interpretation, item.profile, item.source_path,
                         item.offset, item.seq, state_to_int(item.state), item.state, item.file_type,
                         item.sync_state, item.refers_to))

            # The profile-relative source_item the XLSX sheets show and JSONL carries,
            # derived by the same function rather than by each INSERT, so the three
            # outputs cannot drift apart. source_path keeps the absolute path.
            output_db.create_function('profile_relative_path', 2, profile_relative_path,
                                      deterministic=True)
            for source_item_table in ('storage', 'service_workers', 'extension_data', 'sync_data'):
                c.execute(f'UPDATE {source_item_table} '
                          f'SET source_item = profile_relative_path(source_path, profile)')

            if self.__dict__.get('installed_extensions'):
                for extension in self.installed_extensions['data']:
                    # permissions is a parsed list on Chrome records (a JSON string on
                    # Firefox ones); serialize to JSON here at the storage boundary.
                    permissions = extension.permissions
                    if permissions is not None and not isinstance(permissions, str):
                        permissions = json.dumps(permissions)
                    c.execute(
                        'INSERT INTO installed_extensions (name, description, version, ext_id, profile, '
                        'permissions, manifest, not_parsed) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                        (extension.name, extension.description, extension.version, extension.ext_id,
                         extension.profile, permissions, extension.manifest,
                         # What this browser's parser does not read; NULL for Chrome.
                         ', '.join(extension.not_parsed) or None))

            for preference_group in self.preferences:
                title = preference_group.get('presentation', {}).get('title')
                current_group = None
                for preference in preference_group.get('data', []):
                    group_value = preference_field(preference, 'group')
                    name_value = preference_field(preference, 'name')
                    value_value = preference_field(preference, 'value')
                    description_value = preference_field(preference, 'description')

                    if group_value and is_empty(name_value) and is_empty(value_value) and is_empty(description_value):
                        current_group = group_value
                        continue

                    if group_value:
                        current_group = group_value
                    elif current_group:
                        group_value = current_group

                    c.execute(
                        'INSERT INTO preferences (group_name, name, value, description, title) '
                        'VALUES (?, ?, ?, ?, ?)',
                        (group_value, name_value, preference_cell(value_value),
                         preference_cell(description_value), title))

            for window in self.session_window_records():
                rect = window.get('window_rect') or {}
                c.execute(
                    'INSERT INTO session_windows (profile, browser, window_id, timestamp, window_type, '
                    'window_state, x, y, width, height, app_name, active, selected_tab_index, tab_count, '
                    'closed, closed_at, source_item) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (window.get('profile'), window['source_long'].split(' ')[0], window['window_id'],
                     # Written like the timeline's times; NULL rather than the epoch when no
                     # navigation dates the window.
                     sql_date(datetime.datetime.fromisoformat(window['datetime']))
                     if window['timestamp_desc'] != 'Not a time' else None,
                     window.get('window_type'), window.get('window_state'),
                     rect.get('x'), rect.get('y'), rect.get('width'), rect.get('height'),
                     window.get('app_name'), window.get('active'), window.get('selected_tab_index'),
                     window.get('tab_count'), window.get('closed'), sql_date(window.get('closed_at')),
                     window.get('source_item')))
                for tab in window.get('tabs', []):
                    c.execute(
                        'INSERT INTO session_tabs (profile, window_id, tab_id, tab_index, selected, pinned, '
                        'tab_group, extension_app_id, user_agent_override, selected_nav_index, '
                        'navigation_count, url, title, closed, source_item) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        (window.get('profile'), window['window_id'], tab['tab_id'], tab.get('index'),
                         tab.get('selected'), tab.get('pinned'), tab.get('group'),
                         tab.get('extension_app_id'), tab.get('user_agent_override'),
                         tab.get('selected_nav_index'), tab.get('navigation_count'),
                         tab.get('url'), tab.get('title'), False, window.get('source_item')))
                for tab in window.get('closed_tabs', []):
                    c.execute(
                        'INSERT INTO session_tabs (profile, window_id, tab_id, selected, pinned, '
                        'selected_nav_index, navigation_count, url, title, closed, closed_at, navigation, '
                        'source_item) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        (window.get('profile'), window['window_id'], tab['tab_id'], False, tab.get('pinned'),
                         tab.get('selected_nav_index'), tab.get('navigation_count'),
                         tab.get('url'), tab.get('title'), True,
                         # As JSONL wrote it, keeping its precision; NULL when absent.
                         sql_date(tab.get('closed_at')),
                         json.dumps(tab.get('navigation', []), ensure_ascii=False),
                         window.get('source_item')))

        output_db.close()

    def generate_jsonl(self, output_file):
        with open(output_file, mode='w') as jsonl:
            unparsed_count = 0
            unparsed_types = collections.Counter()

            def write_jsonl_record(record):
                nonlocal unparsed_count
                record_json = json.dumps(record, cls=HindsightEncoder)
                if record_json == 'null':
                    # HindsightEncoder has no branch for this class, so the record is
                    # dropped from the output entirely. Naming the class and row_type
                    # makes that diagnosable -- a bare count hides which artifact is
                    # missing, and "some records were skipped" reads as harmless.
                    unparsed_count += 1
                    unparsed_types[
                        f'{type(record).__module__.split(".")[-1]}.{type(record).__name__}'
                        f' (row_type={getattr(record, "row_type", None)!r})'] += 1
                    return
                jsonl.write(record_json)
                jsonl.write('\n')

            for parsed_artifact in self.parsed_artifacts:
                write_jsonl_record(parsed_artifact)
            for parsed_storage in self.parsed_storage:
                write_jsonl_record(parsed_storage)
            for parsed_extension_data in self.parsed_extension_data:
                write_jsonl_record(parsed_extension_data)
            for parsed_sync_data in self.parsed_sync_data:
                write_jsonl_record(parsed_sync_data)
            for preference_group in self.preferences:
                current_group = None
                for preference in preference_group.get('data', []):
                    group_value = preference.get('group')
                    name_value = preference.get('name')
                    value_value = preference.get('value')
                    description_value = preference.get('description')

                    is_header_row = (
                        group_value and
                        name_value is None and
                        value_value is None and
                        description_value is None
                    )
                    if is_header_row:
                        current_group = group_value
                        continue

                    if group_value:
                        current_group = group_value
                    elif current_group:
                        group_value = current_group

                    preference_record = {
                        'source_short': 'WEBHIST',
                        'source_long': 'Chrome Preferences',
                        'parser': f'hindsight/{__version__}',
                        'timestamp_desc': 'Not a time',
                        'data_type': 'chrome:preferences:entry',
                        'datetime': '1970-01-01T00:00:00.000000+00:00',
                        'group': group_value,
                        'name': name_value,
                        'value': value_value,
                        'description': description_value,
                        'message': f'{name_value or ""}: {value_value or ""}',
                    }
                    preference_record = {k: v for k, v in preference_record.items() if v is not None}
                    HindsightEncoder.apply_browser_family(
                        preference_record, preference_group.get('browser'))
                    write_jsonl_record(preference_record)
            installed_extensions = getattr(self, 'installed_extensions', None)
            if installed_extensions and installed_extensions.get('data'):
                for extension in installed_extensions['data']:
                    write_jsonl_record(extension)
            for window_record in self.session_window_records():
                write_jsonl_record(window_record)
            if unparsed_count:
                log.error(
                    f'{unparsed_count} record(s) could not be written to JSONL and are '
                    f'MISSING from this output; HindsightEncoder returned nothing for '
                    f'them, which it should no longer do for any class:')
                for name, count in unparsed_types.most_common():
                    log.error(f'  - {count} x {name}')

    @staticmethod
    def only_closed_tabs(window_id, tabs):
        """Whether a window had tabs and every one of them was closed."""
        closed = [bool(t.get('closed')) for t in tabs.values() if t.get('window_id') == window_id]
        return bool(closed) and all(closed)

    def session_window_records(self):
        """One JSONL record per window in each profile's session structure.

        The Sessions sheet is built from this structure, but until now none of it reached
        JSONL: the windows in the browser's saved session, their size, position and
        state, and which tabs each holds in what order. Session rows carry a window_id
        that matches these records, so a window that was closed during the session is
        here too, marked closed.
        """
        for session in getattr(self, 'session_structures', None) or []:
            browser = session.get('browser', 'Chrome')
            prefix = browser.lower()
            tabs = session.get('tabs', {})
            tab_groups = session.get('tab_groups', {})
            tab_current_urls = session.get('tab_current_urls', {})
            tab_nav_stacks = session.get('tab_nav_stacks', {})
            active_window = session.get('active_window')

            for window_id, win in session.get('windows', {}).items():
                window_tabs = sorted(
                    ((tid, t) for tid, t in tabs.items()
                     if t.get('window_id') == window_id and not t.get('closed')),
                    key=lambda x: (x[1].get('index') is None, x[1].get('index') or 0))
                selected_tab_index = win.get('selected_tab_index')

                # A tab closed since was still used in this window, and is all there is to
                # date a window whose tabs were all closed.
                latest = None
                for tab_id, tab in tabs.items():
                    if tab.get('window_id') != window_id:
                        continue
                    for _, _, when in tab_nav_stacks.get(tab_id, {}).values():
                        if isinstance(when, datetime.datetime) and (
                                latest is None or utc_instant(when) > utc_instant(latest)):
                            latest = when

                tab_records = []
                for tab_id, tab in window_tabs:
                    url, title = tab_current_urls.get(tab_id, ('', ''))
                    stack = tab_nav_stacks.get(tab_id, {})
                    group = tab_groups.get(tab.get('group_token'), {}).get('title') if tab.get('group_token') else None
                    tab_record = {
                        'tab_id': tab_id,
                        'index': tab.get('index'),
                        'selected': tab.get('index') is not None and tab.get('index') == selected_tab_index,
                        'pinned': bool(tab.get('pinned')),
                        'group': group,
                        'extension_app_id': tab.get('extension_app_id'),
                        'user_agent_override': tab.get('user_agent_override'),
                        'selected_nav_index': tab.get('selected_nav_index'),
                        'navigation_count': len(stack),
                        'url': url or None,
                        'title': title or None,
                    }
                    tab_records.append({k: v for k, v in tab_record.items() if v is not None})

                # Its closed tabs, each with its whole history: the Timeline carries only
                # the page each was showing when it closed (#327).
                closed_records = []
                for tab_id, tab in sorted(
                        ((tid, t) for tid, t in session.get('closed_tabs', {}).items()
                         if t.get('window_id') == window_id),
                        key=lambda x: (x[1].get('closed_at') is None,
                                       utc_instant(x[1].get('closed_at')) or 0, x[0])):
                    url, title = tab_current_urls.get(tab_id, ('', ''))
                    stack = tab_nav_stacks.get(tab_id, {})
                    closed_at = tab.get('closed_at')
                    closed_record = {
                        'tab_id': tab_id,
                        'closed_at': closed_at.isoformat() if closed_at else None,
                        'selected_nav_index': tab.get('selected_nav_index'),
                        'pinned': tab.get('pinned'),
                        'navigation_count': len(stack),
                        'url': url or None,
                        'title': title or None,
                        'navigation': [{'nav_index': nav_idx, 'url': nav_url,
                                        'title': nav_title or None}
                                       for nav_idx, (nav_url, nav_title, _) in sorted(stack.items())],
                        'seen_in': tab.get('sources') or None,
                    }
                    closed_records.append({k: v for k, v in closed_record.items() if v is not None})

                closed = bool(win.get('closed'))
                closed_at = win.get('closed_at')
                active = window_id == active_window and not closed
                state_note = (' [Closed]' if closed
                              else ' [All tabs closed]' if self.only_closed_tabs(window_id, tabs) else '')
                summary = ' | '.join(part for part in (
                    win.get('type'), win.get('show_state'), win.get('bounds')) if part)
                record = {
                    'source_short': 'WEBHIST',
                    'source_long': f'{browser} Sessions',
                    'parser': f'hindsight/{__version__}',
                    'profile': session.get('profile'),
                    'data_type': f'{prefix}:session:window',
                    # A window has no time of its own; its latest navigation says when it
                    # was last known to be in use.
                    'timestamp_desc': 'Last Navigation Time' if latest else 'Not a time',
                    'datetime': latest.isoformat() if latest else '1970-01-01T00:00:00.000000+00:00',
                    'window_id': window_id,
                    'source_item': session.get('source_file'),
                    'window_type': win.get('type'),
                    'window_state': win.get('show_state'),
                    'window_rect': win.get('rect'),
                    'app_name': win.get('app_name'),
                    'active': active,
                    'closed': closed,
                    'closed_at': closed_at.isoformat() if closed_at else None,
                    'selected_tab_index': selected_tab_index,
                    'tab_count': len(tab_records),
                    'tabs': tab_records,
                    'closed_tabs': closed_records or None,
                    'message': f'Window {window_id}: {summary}, {len(tab_records)} '
                               f'tab{"" if len(tab_records) == 1 else "s"}'
                               f'{f", {len(closed_records)} closed" if closed_records else ""}'
                               f'{" [Active]" if active else ""}{state_note}',
                }
                yield {k: v for k, v in record.items() if v is not None}
