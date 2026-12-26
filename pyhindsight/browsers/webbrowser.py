import abc
import contextlib
import dataclasses
import datetime
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import typing
import urllib.parse
import weakref
import rich.align
import rich.columns
import rich.console
import rich.live
import rich.panel
import rich.spinner
import rich.table
import rich.text
from pyhindsight import utils
from pyhindsight.artifact_filter import ArtifactFilter

log = logging.getLogger(__name__)

# A cookie's host and path, with no scheme: ".example.com/", "www.example.com".
_BARE_HOST_RE = re.compile(r'\.?\w[\w-]*(\.[\w-]+)*\.?(/|$)')

# Per-artifact outcomes that are not record counts. A count is always a count:
# "couldn't read this" and "read it, found nothing" have to stay distinguishable.
ARTIFACT_STATUS_FAILED = 'failed'
ARTIFACT_STATUS_SKIPPED = 'skipped'
ARTIFACT_STATUS_PARTIAL = 'partial'

# Marks a row whose parser is still running, so the table renders a spinner for it.
_SPINNER = object()


def spinner_name(console):
    """Return a spinner whose frames the console's encoding can represent.

    rich swaps its box characters for ASCII when the encoding cannot carry them
    (`ConsoleOptions.ascii_only`) but does not do the same for `Spinner`, whose default
    "dots" frames are Braille. On a cp1252 stream those frames are what raises.
    """
    return 'line' if console.options.ascii_only else 'dots'


# What --progress accepts. "auto" resolves to "live" or "plain"; see resolve_progress_mode.
# "live" forces the table where auto would not pick it, such as a pipe that is shown live.
PROGRESS_MODES = ('auto', 'live', 'plain', 'none')


def resolve_progress_mode(mode, stream=None):
    """The progress output to use: "live", "plain" or "none".

    "auto" (or None) is the live table when `stream` (stdout by default) is a terminal
    and plain lines otherwise, as ls, git and pip decide. A table redrawn in place is
    for someone watching it; piped, redirected or in CI, it is not a log, and one line
    per artifact can be grepped and diffed across runs.
    """
    if mode not in (None, 'auto'):
        return mode
    stream = sys.stdout if stream is None else stream
    try:
        return 'live' if stream.isatty() else 'plain'
    except (AttributeError, ValueError):  # no isatty(), or a closed stream
        return 'plain'


# ASCII control characters, as the escapes write_plain_line() gives them, so a newline in
# a profile path or a plugin's result cannot split one record across two lines.
_CONTROL_ESCAPES = {code: f'\\x{code:02x}' for code in [*range(0x20), 0x7f]}

# The streams a plain line has failed on, so later lines to the same stream are not
# tried. Per stream and not for the whole process: a later run with a working stdout
# gets its progress. A stream that cannot be weakly referenced or hashed, which any
# object a caller assigns to sys.stdout may be, is kept in the list instead and found by
# identity; holding it there keeps its id from passing to another stream.
_failed_streams = weakref.WeakSet()
_failed_unhashable_streams = []


def _has_failed(stream):
    try:
        if stream in _failed_streams:
            return True
    except TypeError:  # weakly referenced but not hashable
        pass
    return any(failed is stream for failed in _failed_unhashable_streams)


def _mark_failed(stream):
    try:
        _failed_streams.add(stream)
    except TypeError:  # cannot be weakly referenced, or not hashable
        _failed_unhashable_streams.append(stream)


def plain_line_text(text):
    """`text` as write_plain_line() writes it: printable ASCII, everything else escaped."""
    return (text.encode('ascii', 'backslashreplace').decode('ascii')
            .translate(_CONTROL_ESCAPES))


def write_plain_line(text):
    """Write one line of plain progress to stdout.

    Printable ASCII by construction, so it is safe on any stream encoding without relying
    on utils.make_stdout_resilient() to rescue it, and one record is always one line:
    anything else, such as a non-ASCII profile path or a newline in a plugin's result, is
    written as a backslash escape. Flushed at once, so a reader of the pipe sees each
    artifact as it finishes.

    A write that fails, such as to a pipe whose reader has gone (`| head`) or a redirect
    onto a full disk, loses only the progress line: it is written between parsers, and
    letting it raise would stop every artifact after it from being parsed. After the
    first failure on a stream no more lines are tried on it.
    """
    stream = sys.stdout
    if stream is None or _has_failed(stream):
        return
    try:
        print(plain_line_text(text), file=stream, flush=True)
    except (OSError, ValueError):  # ValueError: a closed stream
        _mark_failed(stream)
        log.warning('Could not write progress to stdout; parsing goes on without it',
                    exc_info=True)


# Every collection a parser can deliver results into. The driver snapshots their sizes
# around each parser so it can catch the one failure a count cannot reveal on its own:
# results parsed and counted, then dropped before they reach any of these.
RESULT_COLLECTIONS = (
    'parsed_artifacts',
    'parsed_storage',
    'parsed_extension_data',
    'parsed_sync_data',
    'preferences',
    'installed_extensions',
    '_extensions_by_id',
    'session_structure',
)



class ParseResult(typing.NamedTuple):
    """What a parser produced, when some of it could not be read.

    Failures come at two levels, and they are not interchangeable:

    * **records** -- the source was opened and enumerated, and individual items in it
      could not be decoded. Coverage is known and the loss is bounded: "900 entries,
      5 of them corrupt".
    * **sources** -- a whole store, database, origin folder, or file could not be
      opened at all. Coverage is *unknown* and the loss is unbounded: the source might
      have held nothing or a hundred thousand records, and there is no way to tell.

    That asymmetry is why they are counted separately. A count with unparsed sources
    behind it cannot be used to say "the profile contained N of these", which is
    exactly the kind of claim a report should not make by accident.
    """

    count: int
    unparsed_sources: int = 0
    unparsed_records: int = 0

    @property
    def is_partial(self):
        return bool(self.unparsed_sources or self.unparsed_records)


class ParseFailures:
    """Collects a parser's unparsed sources and records, logging each as it happens.

    A parser that swallows an exception to keep going should record it here instead of
    only logging it, so what the run reports and what the log explains cannot drift.
    The per-failure detail is written at the moment of failure (naming the source and
    the reason); the *totals* are logged by the driver from the recorded result, so the
    numbers in the log are by construction the numbers on screen.
    """

    # Lists that each unparsed source is also added to, as (name, reason), while open; see
    # collect().
    _collecting = []

    @classmethod
    @contextlib.contextmanager
    def collect(cls):
        """Gather the unparsed sources every ParseFailures records inside the `with`."""
        reported = []
        cls._collecting.append(reported)
        try:
            yield reported
        finally:
            # By identity: list.remove() would take the first list equal to this one, such
            # as an empty list of a collect() it is nested in.
            cls._collecting[:] = [other for other in cls._collecting if other is not reported]

    def __init__(self, artifact_label):
        self.artifact_label = artifact_label
        self.sources = []
        self.records = []
        # Batches reported through record_batch(), and the records they stand for.
        self.record_batches = []
        self._batched_record_count = 0
        self._seen = set()

    def _note(self, bucket, name, reason):
        """Add (name, reason) once. Re-reporting the same failure would inflate the
        totals: some parsers read a file in more than one pass, and a file that is
        truncated fails identically in each of them -- that is one unparsed source, not
        one per pass."""
        entry = (str(name), str(reason))
        if entry in self._seen:
            return False
        self._seen.add(entry)
        bucket.append(entry)
        return True

    def source(self, name, reason):
        """Record a store/database/origin/file that could not be read at all."""
        if self._note(self.sources, name, reason):
            log.warning(f' - Unparsed source in {self.artifact_label}: {name} ({reason})')
            for reported in self._collecting:
                reported.append((str(name), str(reason)))

    def record(self, name, reason):
        """Record a single item that could not be decoded."""
        if self._note(self.records, name, reason):
            log.debug(f' - Unparsed record in {self.artifact_label}: {name} ({reason})')

    def record_batch(self, name, reason, count):
        """Record `count` items from one source that were read but not kept.

        For losses too numerous to itemize, such as everything past a per-store cap.
        Logged once, at warning, with the count stated in `reason`, rather than once
        per item; the count still adds to the unparsed records, so the run's totals
        include it.
        """
        if count > 0 and self._note(self.record_batches, name, reason):
            self._batched_record_count += count
            log.warning(f' - Unparsed records in {self.artifact_label}: {name} ({reason})')

    def result(self, count):
        """Package `count` with what was lost, for the parser to return."""
        return ParseResult(count, len(self.sources),
                           len(self.records) + self._batched_record_count)




@dataclasses.dataclass
class ArtifactResult:
    """What one artifact produced within one profile.

    `count` and `status` are mutually exclusive in practice: an artifact either
    yielded a number of records or it didn't yield one (and `status` says why).
    `label` is how the artifact is named on screen and in output.

    These three facets used to live in three parallel dicts (`artifacts_counts`,
    `artifacts_display`, `artifacts_status`) with nothing keeping their keys in step,
    so an artifact could pick up a label under one key and a count under another and
    be reported twice -- once correctly, once as a phantom "0". One record per
    artifact per profile makes that impossible.
    """

    key: str
    label: str = None
    count: int = None
    status: str = None
    # Set when the artifact parsed but some of it could not be read. See ParseResult
    # for why the two levels are counted separately.
    unparsed_sources: int = 0
    unparsed_records: int = 0
    # Why this artifact could not be read, when it couldn't -- kept on the record so a
    # summary can state the reason rather than pointing at another log line.
    detail: str = None

    @property
    def is_empty(self):
        return self.label is None and self.count is None and self.status is None

    @property
    def is_partial(self):
        return bool(self.unparsed_sources or self.unparsed_records)

    def describe_unparsed(self):
        """'3 sources, 5 records unparsed', or '' when nothing was lost."""
        parts = []
        if self.unparsed_sources:
            parts.append(f'{self.unparsed_sources} '
                         f'source{"s" if self.unparsed_sources != 1 else ""}')
        if self.unparsed_records:
            parts.append(f'{self.unparsed_records} '
                         f'record{"s" if self.unparsed_records != 1 else ""}')
        return f'{", ".join(parts)} unparsed' if parts else ''


# Sorts before any real timestamp; only ever used to order un-timestamped items among
# themselves, never rendered.
_UNTIMED_PLACEHOLDER = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
_UTC_MAX = datetime.datetime.max.replace(tzinfo=datetime.timezone.utc)


def utc_instant(timestamp):
    """`timestamp` as the UTC instant it names, for ordering and comparing only.

    Parsers convert times into the run's chosen timezone, one tzinfo object, and Python
    compares two datetimes that share a tzinfo by clock reading alone, ignoring fold. In
    the hour that repeats when clocks go back, that puts a later time first (01:10 EST
    before 01:50 EDT). Converting to UTC compares the instants instead. A naive time is
    taken as UTC, since mixing naive and aware datetimes raises; None stays None. A time
    whose UTC instant is past datetime's range (datetime.max, the stand-in for a value
    too large to convert, in a zone behind UTC) is clamped to the end of the range
    rather than raising. Never store the result: records keep their time in the zone
    they are shown in.
    """
    if timestamp is None:
        return None
    if timestamp.tzinfo is None:
        return timestamp.replace(tzinfo=datetime.timezone.utc)
    try:
        return timestamp.astimezone(datetime.timezone.utc)
    except OverflowError:
        return _UTC_MAX if timestamp.year == datetime.MAXYEAR else _UNTIMED_PLACEHOLDER


def timeline_sort_key(item):
    """Order artifacts by time, putting items that have no timestamp at the end.

    An artifact with no usable time is still evidence, so it is neither dropped nor given
    an invented date. Sorting it last keeps the Timeline opening on real activity instead
    of on a block of placeholder values, which is why those rows previously had to be
    hidden. `timestamp is None` sorts after every real datetime because False < True.
    Times are ordered by their UTC instant (see utc_instant).
    """
    timestamp = getattr(item, 'timestamp', None)
    if timestamp is None:
        return True, _UNTIMED_PLACEHOLDER
    return False, utc_instant(timestamp)


def versions_for_schema(database, schema_version, schema_versions, browser_name):
    """The browser versions that leave 'database' with 'schema_version'.

    'schema_versions' is {browser version: {database: schema version}}. A browser migrates
    a database to its own schema version when it opens it, so a match is the newest
    version that opened the file. A schema version between two releases' was written by a
    pre-release build of the later release, and maps to that release.

    Returns None when the data can't place the schema version: a database it doesn't
    cover, or a version older than it goes back. A version newer than any in the data maps
    to the newest browser version the data has, with a warning that the data is out of date.
    """
    if schema_version is None:
        return None

    releases = [(version, schema_versions[version][database])
                for version in sorted(schema_versions) if database in schema_versions[version]]
    if not releases:
        return None

    matches = []
    previous = None
    for version, release_schema_version in releases:
        if schema_version == release_schema_version or \
                (previous is not None and previous < schema_version < release_schema_version):
            matches.append(version)
        previous = release_schema_version
    if matches:
        return matches

    newest_version, newest_schema_version = releases[-1]
    if schema_version > newest_schema_version:
        log.warning(f'{database} has schema version {schema_version}, newer than any {browser_name} release this '
                    f'version of Hindsight knows ({browser_name} {newest_version}, schema version '
                    f'{newest_schema_version}). Reporting it as {browser_name} {newest_version}; a newer '
                    f'Hindsight may place it exactly.')
        return [newest_version]
    return None


class ProcessingDisplay:
    """Live, grouped progress table shared across browsers.

    Obtained via ``WebBrowser.processing_display(group_order)`` and used as a
    context manager. Each browser's ``process()`` owns its own file-presence
    gating and group labels; this driver owns only the presentation (the
    ``rich.live`` table, spinner, and bracketed counts). It reads browser state
    (``artifacts_counts`` / ``artifacts_display`` / ``profile_path`` /
    ``browser_name`` / ``display_version``) but holds no parser-specific logic.

    Usage:
        with self.processing_display(["Group A", "Group B"]) as driver:
            driver.group("Group A")
            driver.run('URL', 'History', self.get_history, path, 'History', ...,
                       display_value='URL records', artifact='history')

    The parser returns its record count (or None if it could not read the artifact);
    the driver records it under `count_key`. See `run()`.
    """

    count_width = 7
    table_width = 50  # Consistent width for tables and panel

    def __init__(self, browser, group_order):
        self.browser = browser
        self.group_order = list(group_order)
        self.current_group = self.group_order[0] if self.group_order else 'Artifacts'
        self.output_groups = {}
        self.console = rich.console.Console()
        self._live = None

    def __enter__(self):
        self._live = rich.live.Live(
            self._build_live_view(), console=self.console, refresh_per_second=4)
        self._live.__enter__()
        return self

    def __exit__(self, *exc_info):
        # Tearing the display down must never stand in for an exception that is
        # already propagating. rich flushes buffered output here, and with stdout
        # redirected on Windows that write can raise UnicodeEncodeError on the
        # spinner glyphs, replacing the real traceback with a bogus one and sending
        # anyone reading a CI log after the wrong bug.
        try:
            self._live.__exit__(*exc_info)
        except Exception:
            log.debug('Could not tear down the live progress display', exc_info=True)
        return False

    def group(self, name):
        """Set the group subsequent run() calls are bucketed under."""
        self.current_group = name

    @staticmethod
    def _reported(folder, names, base):
        """Whether a parser already counted `folder`, or something in it, as unparsed.

        Parsers name a source by its path, by a part of the path from below `base` (the
        profile), or by the name of the folder it is in, such as an extension's id.
        """
        def parts(path):
            return [part for part in os.path.normcase(utils.short_path(path)).replace('\\', '/').split('/') if part]
        folder_parts = parts(folder)
        below = len(parts(base)) if base else 0
        for name in names:
            name_parts = parts(name)
            if not name_parts:
                continue
            if os.path.isabs(name):
                common = min(len(name_parts), len(folder_parts))
                if name_parts[:common] == folder_parts[:common]:
                    return True
                continue
            for start in range(below, len(folder_parts)):
                tail = folder_parts[start:]
                common = min(len(tail), len(name_parts))
                if tail[:common] == name_parts[:common]:
                    return True
        return False

    @staticmethod
    def _paths_read(args, reads):
        """The paths to check for links before a parser is called with `args`."""
        if reads is not None:
            return reads
        if not args or not isinstance(args[0], str) or not os.path.isabs(args[0]):
            return []
        if len(args) == 1:
            return [args[0]]
        if not isinstance(args[1], str):
            return []  # a list of files, each checked as it is read
        # A database's sidecar files are checked when it is opened; see utils.open_sqlite_db.
        return [os.path.join(args[0], args[1])]

    def run(self, label, count_key, func, *args, display_value=None,
            artifact=None, reads=None, **kwargs):
        """Show a spinner row, run the parser, then record what it produced.

        This is the single place an artifact result is written. The driver already
        knows the artifact's key, its label, and whether the run's filter wants it, so a
        parser only has to say what it found. It returns one of:

        * an ``int`` -- that many records, everything readable;
        * a ``ParseResult`` -- a count plus what could not be read (see ParseFailures);
        * ``None`` -- the artifact could not be read at all.

        Parsers used to write into a shared `artifacts_counts` dict under a key they
        derived themselves, which meant two layers were independently naming the same
        artifact -- the source of every count/label/status key mismatch this removes.

        ``artifact`` is the catalog name from ``pyhindsight.artifact_filter`` that
        ``--only`` / ``--skip`` select on. An excluded artifact is recorded as skipped
        and its parser is never called, so a filtered-out artifact never reads as an
        artifact that wasn't there.

        ``reads`` lists the files and directories the parser reads, for one whose
        arguments don't start with a directory and a name in it. When any of them holds a
        link that leads out of the evidence, the parser is not called and the artifact is
        recorded as failed, naming the link.
        """
        group_rows = self.output_groups.setdefault(self.current_group, [])
        display_label = display_value or label

        artifact_filter = self.browser.artifact_filter
        if artifact_filter and not artifact_filter.should_parse(artifact):
            artifact_filter.note_skipped(artifact)
            result = self.browser.record_artifact(
                count_key, label=display_label, status=ARTIFACT_STATUS_SKIPPED)
            log.info(f' - Skipping {label} ({artifact}); excluded by artifact filter')
            group_rows.append((display_label, 'skipped', None))
            self._row_finished(display_label, 'skipped', result)
            return

        group_rows.append((display_label, _SPINNER, None))
        self._row_started(display_label)

        detail = None
        unreadable = []
        try:
            paths = self._paths_read(args, reads)
            links = [link for path in paths for link in self.browser.outside_links(path)]
            unreadable = [folder for path in paths for folder in self.browser.unreadable_folders(path)]
        except OSError as e:
            # Whether the entry is a link is unknown, so nothing is read through it.
            detail = f'could not be checked for links that lead outside the input folder, so it was not read ({e})'
            log.warning(f' - {display_label}: {detail}')
        else:
            for link in links:
                log.warning(f' - {display_label}: {utils.describe_outside_link(*link)}')
            if links:
                detail = utils.describe_outside_link(*links[0])
            if len(links) > 1:
                detail += f' (and {len(links) - 1} more such links)'
        if detail:
            result = self.browser.record_artifact(
                count_key, label=display_label, status=ARTIFACT_STATUS_FAILED, detail=detail)
            group_rows[-1] = (display_label, 'Failed', self._unparsed_note(result))
            self._row_finished(display_label, 'Failed', result)
            return

        # Many parsers pass over a folder they can't list, which would read as an empty one.
        folder_detail = None
        for folder, error in unreadable:
            log.warning(f' - {display_label}: {utils.short_path(folder)} could not be read ({error})')
        if unreadable:
            folder_detail = f'{utils.short_path(unreadable[0][0])} could not be read ({unreadable[0][1]})'
            if len(unreadable) > 1:
                folder_detail += f' (and {len(unreadable) - 1} more such folders)'

        sizes_before = self.browser.collection_sizes()
        self.browser.last_open_failure = None
        parser_error = None
        reported = []
        try:
            with ParseFailures.collect() as reported:
                returned = func(*args, **kwargs)
        except Exception as e:
            # A parser that raises must not cost the analyst the report for every other
            # artifact, as a damaged LevelDB log did in issue #374. The traceback goes to
            # the log for whoever fixes the parser. The corpus baselines record each
            # artifact's status, so a parser that starts raising still fails those tests.
            log.exception(f' - {display_label}: the parser raised an error')
            parser_error = f'parser error ({utils.describe_exception(e)})'
            returned = None
        sizes_after = self.browser.collection_sizes()
        open_failure = self.browser.last_open_failure

        # Each folder that couldn't be listed is an unparsed source, unless the parser
        # already counted it.
        names = [name for name, _ in reported]
        unseen = [folder for folder, _ in unreadable
                  if not self._reported(folder, names, getattr(self.browser, 'profile_path', None))]
        if unseen and parser_error is None and returned is not None:
            if not isinstance(returned, ParseResult):
                returned = ParseResult(returned, 0, 0)
            returned = ParseResult(returned.count, returned.unparsed_sources + len(unseen),
                                   returned.unparsed_records)

        delivered = sum(max(0, sizes_after.get(name, 0) - sizes_before.get(name, 0))
                        for name in sizes_after)
        if parser_error and delivered:
            # Records the parser delivered before it raised are real and stay in the
            # output. What it never reached is unknown, which is what an unparsed
            # source means.
            log.warning(f' - Unparsed source in {count_key}: {parser_error}')
            result = self.browser.record_artifact(
                count_key, label=display_label, count=delivered, unparsed_sources=1,
                status=ARTIFACT_STATUS_PARTIAL, detail=parser_error)
            cell = delivered
        elif parser_error:
            result = self.browser.record_artifact(
                count_key, label=display_label, status=ARTIFACT_STATUS_FAILED,
                detail=parser_error)
            cell = 'Failed'
            log.warning(f' - {display_label}: could not be read; {parser_error}')
        elif returned is None:
            # The parser could not read its artifact. Recorded as a status, never as a
            # count of 0, so "could not read this" stays distinguishable from "read it
            # and found nothing".
            detail = folder_detail or (f'{open_failure[0]}: {open_failure[1]}' if open_failure else None)
            result = self.browser.record_artifact(
                count_key, label=display_label, status=ARTIFACT_STATUS_FAILED,
                detail=detail)
            cell = 'Failed'
            log.warning(f' - {display_label}: could not be read'
                        + (f' -- {detail}' if detail else ''))
        elif isinstance(returned, ParseResult):
            result = self.browser.record_artifact(
                count_key, label=display_label, count=returned.count,
                unparsed_sources=returned.unparsed_sources,
                unparsed_records=returned.unparsed_records,
                status=ARTIFACT_STATUS_PARTIAL if returned.is_partial else None,
                detail=folder_detail)
            cell = returned.count
        else:
            result = self.browser.record_artifact(
                count_key, label=display_label, count=returned)
            cell = returned

        self._reconcile_delivery(result, sizes_before, sizes_after)

        # The summary line is built from the recorded result, so the totals in the log
        # are by construction the totals rendered on screen.
        if result.is_partial:
            log.warning(f' - {display_label}: parsed {result.count}; '
                        f'{result.describe_unparsed()}')
        elif result.count is not None:
            log.info(f' - {display_label}: parsed {result.count}')

        group_rows[-1] = (display_label, cell, self._unparsed_note(result))
        self._row_finished(display_label, cell, result)

    # How a row is shown. run() records every result the same way whichever display is
    # in use; only these, and entering and leaving, differ between them.

    def _row_started(self, label):
        """An artifact's parser is about to run."""
        self._live.update(self._build_live_view())

    def _row_finished(self, label, cell, result):
        """An artifact is done. `cell` is what its Parsed column shows: a count,
        "Failed" or "skipped"."""
        self._live.update(self._build_live_view())

    @staticmethod
    def _reconcile_delivery(result, sizes_before, sizes_after):
        """Warn when a parser reported records but contributed none.

        The count and the records travel separately: the count is returned, the records
        are appended to one of the browser's collections. If a parser reports a positive
        count and nothing grew, the records were built and then dropped -- the report
        shows a confident number for data that is not in the output. That has happened,
        and a count on its own cannot reveal it, because the count is correct.

        Deliberately a weak invariant ("contributed *something*") rather than
        "contributed exactly `count`": several parsers legitimately report a number that
        is not the number of rows they emit -- Firefox's sessionstore counts entries seen
        but emits de-duplicated rows, and Chrome's get_extensions counts extensions on
        disk while its data goes to a different structure entirely.
        """
        if not result.count:
            return
        grew = any(sizes_after.get(name, 0) > sizes_before.get(name, 0)
                   for name in set(sizes_after) | set(sizes_before))
        if not grew:
            log.error(
                f' - {result.label or result.key}: reported {result.count} records but '
                f'contributed none to the output; results were parsed and then dropped')

    @staticmethod
    def _unparsed_note(result):
        """The "Unparsed" cell for a row, or None when the artifact was read in full.

        Written without a leading minus: "1429 records" is a second fact about the
        artifact, not a subtraction from the parsed count. Sources come first and are
        coloured more urgently than records -- a source that would not open could have
        held anything, so it is the finding that stops the parsed number being usable
        as a total.
        """
        if not result.is_partial:
            return None
        text = rich.text.Text()
        if result.unparsed_sources:
            plural = 's' if result.unparsed_sources != 1 else ''
            text.append(f'{result.unparsed_sources} source{plural}', style='red')
        if result.unparsed_sources and result.unparsed_records:
            text.append(', ', style='dim')
        if result.unparsed_records:
            plural = 's' if result.unparsed_records != 1 else ''
            text.append(f'{result.unparsed_records} record{plural}', style='yellow')
        return text

    note_width = 22

    def _render_cell(self, value):
        """The bracketed count for one row."""
        if value is _SPINNER:
            return self._bracketed_spinner()
        return self._bracketed_count(value)

    def _any_unparsed(self):
        """True if anything anywhere in this profile went unparsed.

        Decided once for the whole run rather than per group: a column present on some
        groups and absent on others gives the tables different widths, and the sections
        stop lining up under each other.
        """
        return any(row[2] is not None
                   for rows in self.output_groups.values() for row in rows)

    def _build_table(self, rows, header_label, show_unparsed):
        label_width = self.table_width - self.count_width - 8
        count_width = self.count_width + 8

        # Header row as separate table with center alignment
        header = rich.table.Table(show_header=False, box=None, expand=False)
        header.add_column(justify="left", width=label_width, style="bold on #333333")
        header.add_column(justify="center", width=count_width, style="bold on #333333")
        cells = [rich.text.Text(header_label, style="bold"),
                 rich.text.Text("Parsed", style="bold")]
        if show_unparsed:
            header.add_column(justify="left", width=self.note_width,
                              style="bold on #333333")
            cells.append(rich.text.Text("Unparsed", style="bold"))
        header.add_row(*cells)

        # Content table with right alignment
        table = rich.table.Table(show_header=False, box=None, expand=False)
        table.add_column(overflow="fold", justify="right", width=label_width)
        table.add_column(justify="center", width=count_width, no_wrap=True)
        if show_unparsed:
            table.add_column(justify="left", width=self.note_width, no_wrap=True)
        for row_label, value, note in rows:
            cell = self._render_cell(value)
            if show_unparsed:
                table.add_row(row_label, cell,
                              note if note is not None else rich.text.Text(''))
            else:
                table.add_row(row_label, cell)
        return rich.console.Group(header, table)

    def _build_group_tables(self):
        show_unparsed = self._any_unparsed()
        tables = []
        for group_name in self.group_order:
            rows = self.output_groups.get(group_name, [])
            if not rows:
                continue
            tables.append(rich.align.Align.center(
                self._build_table(rows, group_name, show_unparsed)))
            tables.append(rich.text.Text(""))  # Padding between groups
        return rich.console.Group(*tables)

    def _build_profile_panel(self):
        # Use a table with min_width so panel can expand for long paths
        content = rich.table.Table(show_header=False, box=None, expand=False)
        content.add_column(min_width=self.table_width, overflow="fold")
        content.add_row(f"Path: {self.browser.display_profile_path}")
        content.add_row(f"Detected Browser: {self.browser.browser_and_version()}")
        return rich.align.Align.center(
            rich.panel.Panel(content, title="Profile", border_style="green", padding=(0, 2)))

    def _build_live_view(self):
        return rich.console.Group(self._build_profile_panel(), self._build_group_tables())

    def _bracketed_spinner(self):
        leading = " " * (self.count_width - 1)
        spinner = rich.columns.Columns(
            [rich.text.Text("  [ ", style="dim"), rich.text.Text(leading),
             rich.spinner.Spinner(spinner_name(self.console), text="", style="green"),
             rich.text.Text(" ]  ", style="dim")],
            expand=False,
            equal=False,
            padding=(0, 0))
        return spinner

    def _bracketed_count(self, count, style=None):
        text = rich.text.Text()
        text.append("[ ", style="dim")
        if style is not None:
            text.append(f"{count:>{self.count_width}}", style=style)
        elif str(count) == "Failed":
            text.append(f"{count:>{self.count_width}}", style="red")
        elif str(count) == "skipped":
            text.append(f"{count:>{self.count_width}}", style="yellow")
        elif str(count) == "0":
            text.append(f"{count:>{self.count_width}}", style="dim")
        else:
            text.append(f"{count:>{self.count_width}}")
        text.append(" ]", style="dim")
        return text


class PlainProcessingDisplay(ProcessingDisplay):
    """One line per artifact as it finishes, for output that is not a terminal (#339).

    The same results as the live table, in the same order: the profile once, then for
    each artifact its group, label, what the Parsed column shows, and what went unparsed.
    Nothing is written while a parser runs, so two runs over the same evidence write the
    same lines and can be diffed.
    """

    def __enter__(self):
        write_plain_line(f'Profile: {self.browser.display_profile_path} '
                         f'({self.browser.browser_and_version()})')
        return self

    def __exit__(self, *exc_info):
        return False

    def _row_started(self, label):
        pass

    def _row_finished(self, label, cell, result):
        line = f'[{self.current_group}] {label}: {cell}'
        unparsed = result.describe_unparsed() if result is not None else ''
        if unparsed:
            line += f' ({unparsed})'
        write_plain_line(line)


class QuietProcessingDisplay(ProcessingDisplay):
    """No progress output at all. Results are recorded exactly as with the others."""

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def _row_started(self, label):
        pass

    def _row_finished(self, label, cell, result):
        pass


PROCESSING_DISPLAYS = {
    'live': ProcessingDisplay,
    'plain': PlainProcessingDisplay,
    'none': QuietProcessingDisplay,
}


class PluginDisplay:
    """Progress for the plugin runs, in the same three modes as ProcessingDisplay.

    The command line and the web interface each run the plugins with their own loop;
    both report through this, so --progress covers the whole run and not only the
    parsers. Used as a context manager:

        with PluginDisplay(mode) as display:
            display.started(name, version)
            display.finished(name, version, items)          # or failed=True
    """

    def __init__(self, mode='live', console=None):
        self.mode = mode
        self.console = console or rich.console.Console()
        self.rows = []
        self._live = None

    def __enter__(self):
        if self.mode == 'live':
            self._live = rich.live.Live(self._build_table(), console=self.console,
                                        refresh_per_second=6)
            self._live.__enter__()
        return self

    def __exit__(self, *exc_info):
        # As in ProcessingDisplay.__exit__: tearing down must not replace an exception
        # that is already propagating.
        if self._live is not None:
            try:
                self._live.__exit__(*exc_info)
            except Exception:
                log.debug('Could not tear down the live plugin display', exc_info=True)
        return False

    def started(self, name, version):
        self.rows.append((name, version, _SPINNER, False))
        self._refresh()

    def finished(self, name, version, result, failed=False):
        """A plugin is done: `result` is what it returned, or why it failed."""
        row = (name, version, result, failed)
        if self.rows and self.rows[-1][:2] == (name, version) and self.rows[-1][2] is _SPINNER:
            self.rows[-1] = row
        else:
            self.rows.append(row)  # one that failed to import never started
        self._refresh()
        if self.mode == 'plain':
            write_plain_line(f'Plugin: {name} (v{version}): {result}')

    def _refresh(self):
        if self._live is not None:
            self._live.update(self._build_table())

    def _build_table(self):
        table = rich.table.Table(show_header=False, box=None, expand=False)
        table.add_column(justify="right", min_width=44)
        table.add_column(justify="center", min_width=30)
        for name, version, result, failed in self.rows:
            label = rich.text.Text()
            label.append(f"{name} ")
            label.append(f"(v{version}):", style="dim")
            if result is _SPINNER:
                cell = rich.spinner.Spinner(spinner_name(self.console))
            elif failed:
                cell = rich.text.Text(f"- {result} -", style="red")
            else:
                cell = rich.text.Text()
                cell.append("- ", style="dim")
                cell.append(f"{result}")
                cell.append(" -", style="dim")
            table.add_row(label, cell)
        return rich.align.Align.center(table)


class _DisplayPathFilter(logging.Filter):
    """Put a browser's paths back in the form they were given, in each record logged.

    Installed by WebBrowser.process(). Unlike restore_display_paths(), this swaps a path
    anywhere in the message: a log line is Hindsight's own text, not evidence.
    """

    def __init__(self, browser):
        super().__init__()
        self.browser = browser

    def filter(self, record):
        prefixes = self.browser.display_prefixes()
        if prefixes:
            try:
                message = record.getMessage()
            except Exception:
                # A malformed record; logging reports it when the handler formats it.
                return True
            for long, given in prefixes:
                message = message.replace(long, given)
            record.msg, record.args = message, ()
        return True


class WebBrowser(object):
    # Whether `version` holds browser versions (Chrome 120) rather than a database schema
    # version (Safari's History.db, or a Firefox profile too old to place). Schema numbers
    # can't be written as "v120" or merged into a range with browser versions.
    version_is_browser_version = True

    def __init__(
            self, profile_path, browser_name, cache_path=None, version=None, display_version=None,
            timezone=None, structure=None, no_copy=None, temp_dir=None, artifact_filter=None):
        # A permissive filter by default, so a browser constructed directly (tests,
        # library use) parses everything without the caller having to supply one.
        self.artifact_filter = artifact_filter or ArtifactFilter()
        # Every file is read through profile_path and cache_path, which on Windows are the
        # extended-length form so that nothing past MAX_PATH is lost (see utils.long_path).
        # The report names paths as they were given; process() puts that form back.
        # "As given" is the normalized spelling (see utils.normalize_profile_path), so a
        # browser constructed directly, without AnalysisSession's discovery, still puts an
        # absolute profile and source_path on its records. Normalizing is idempotent, so
        # a path that discovery already normalized is unchanged.
        profile_path = utils.normalize_profile_path(profile_path)
        cache_path = utils.normalize_profile_path(cache_path)
        self.display_profile_path = profile_path
        self.display_cache_path = cache_path
        self.profile_path = utils.long_path(profile_path)
        self.browser_name = browser_name
        self.cache_path = utils.long_path(cache_path)
        # The folders files may be read from. A link that leads out of all of them names a
        # file on this computer, not evidence (see utils.outside_link). AnalysisSession
        # widens it to the whole input folder.
        self.evidence_roots = [path for path in (self.profile_path, self.cache_path) if path]
        # {path: what utils.outside_links found}, as several artifacts can share a directory.
        self._outside_links = {}
        self._unreadable_folders = {}
        # (read through, shown as) for any other directory a parser finds outside both,
        # such as a Firefox cache that Windows keeps beside the profile.
        self.display_path_aliases = []
        # "live", "plain" or "none": which progress display processing_display() gives.
        # AnalysisSession sets it from --progress; see resolve_progress_mode.
        self.progress_mode = 'live'
        self.version = version
        self.display_version = display_version
        self.timezone = timezone
        self.structure = structure
        # {database: its schema version}, from its meta table (Chrome, read by
        # build_structure) or PRAGMA user_version (Firefox, read by determine_version).
        self.schema_versions = {}
        self.parsed_artifacts = []
        self.parsed_storage = []
        self.parsed_extension_data = []
        self.parsed_sync_data = []
        # One record per artifact, keyed by the artifact's count key. The three
        # `artifacts_*` mappings below are views onto these records, not separate
        # stores, so a label and a count can never end up under different keys.
        self.artifact_results = {}
        # (path, reason) of the most recent database that could not be opened; the
        # driver consumes it so a failed artifact can name the file and the reason.
        self.last_open_failure = None
        self.preferences = []
        self.no_copy = no_copy
        self.temp_dir = temp_dir
        # The directory copy_dir() made for this browser's database copies, if any.
        self._copy_dir = None
        self.origin_hashes = {}
        self.installed_extensions = {}

        if self.version is None:
            self.version = []

    def browser_and_version(self):
        """The browser's name and version as the progress display shows them.

        'Chrome v120' for a browser version. Anything else is already labelled
        ('History.db schema v15'), so it follows the name as it is:
        'Safari, History.db schema v15'.
        """
        if self.display_version in (None, ''):
            return f'{self.browser_name}, version unknown'
        if self.version_is_browser_version:
            return f'{self.browser_name} v{self.display_version}'
        return f'{self.browser_name}, {self.display_version}'

    def process(self, *args, **kwargs):
        """Parse the profile, then delete the database copies made while parsing it.

        The teardown lives here rather than in each browser's parse_profile(), so it runs
        for anything that drives a browser directly (a library caller as well as the
        analysis session), and runs even when parsing raises.
        """
        # The log names paths as they were given too. Parsers log the paths they read
        # from, so the swap is made on the way out, for every record logged meanwhile.
        log_filter = _DisplayPathFilter(self)
        handlers = list(logging.getLogger().handlers)
        for handler in handlers:
            handler.addFilter(log_filter)
        try:
            return self.parse_profile(*args, **kwargs)
        finally:
            # Records gathered before a failure are restored as well, for a library
            # caller that keeps them.
            try:
                self.restore_display_paths()
            finally:
                for handler in handlers:
                    handler.removeFilter(log_filter)
                self.remove_temp_dir()

    def display_prefixes(self):
        """[(read through, shown as)] for each directory read through another form."""
        pairs = [(self.profile_path, self.display_profile_path),
                 (self.cache_path, self.display_cache_path), *self.display_path_aliases]
        pairs = [(long, given) for long, given in pairs if long and given is not None and long != given]
        # Longest first, so a cache inside the profile maps by its own entry.
        return sorted(pairs, key=lambda pair: len(pair[0]), reverse=True)

    def restore_display_paths(self):
        """Report every path in the form it was given, not the form it was read through.

        Parsers build paths from profile_path and cache_path, the extended-length form on
        Windows, and records carry them: the profile, and the absolute source path of
        many a record. That form is how the files were opened, not what the examiner
        pointed Hindsight at, so it is swapped back here, once, rather than at each of the
        hundred-odd places a record is built.

        Only a string that starts with one of display_prefixes() changes. A value read
        from the evidence that merely starts with \\\\?\\ is the evidence, and stays as it
        is. Lists, dicts, tuples and Hindsight's own objects are searched at any depth, so
        a parser that nests a path in a record is covered without having to know.

        Known risk: a value from the evidence that starts with one of those directories
        in its long form is changed too. That takes a profile analyzed in place whose
        browser recorded its own path as \\\\?\\..., so it is unlikely, but it is a change
        to evidence. Restoring only the fields that hold paths Hindsight built (profile,
        source_path, source_item, ...) would rule it out. That was considered and not done
        for now: every parser that adds a path field would have to remember to list it,
        and one that forgot would put the long form in the report.
        """
        prefixes = self.display_prefixes()
        if not prefixes:
            return
        seen = set()

        def restored(value):
            if isinstance(value, str):
                for long, given in prefixes:
                    if value.startswith(long) and value[len(long):len(long) + 1] in ('', '\\', '/'):
                        return given + value[len(long):]
                return value
            if id(value) in seen:
                return value
            if isinstance(value, list):
                seen.add(id(value))
                value[:] = [restored(item) for item in value]
            elif isinstance(value, dict):
                seen.add(id(value))
                for key, item in value.items():
                    value[key] = restored(item)
            elif isinstance(value, tuple):
                items = [restored(item) for item in value]
                if any(new is not old for new, old in zip(items, value)):
                    return type(value)._make(items) if hasattr(value, '_make') else tuple(items)
            elif (type(value).__module__.startswith('pyhindsight.')
                    and not isinstance(value, WebBrowser) and hasattr(value, '__dict__')):
                seen.add(id(value))
                fields = vars(value)
                for key, item in fields.items():
                    fields[key] = restored(item)
            return value

        for name in RESULT_COLLECTIONS:
            restored(getattr(self, name, None))

    def parse_profile(self, *args, **kwargs):
        raise NotImplementedError

    def copy_dir(self):
        """The directory this browser copies databases into, created on first use.

        It is a new, uniquely named directory under `temp_dir` (or the system temp
        directory when there is none), used by this browser alone. Copies inside it are
        named only after the database (<dir>/History), so a shared directory would let two
        profiles, or two Hindsight runs using the same default temp path, read or delete
        each other's copies. Creating it here is also what makes remove_temp_dir() safe:
        it deletes only this directory, never the caller's `temp_dir`.
        """
        if self._copy_dir is None:
            if self.temp_dir:
                os.makedirs(self.temp_dir, exist_ok=True)
            self._copy_dir = tempfile.mkdtemp(
                prefix=f'profile-{os.getpid()}-', dir=self.temp_dir or None)
        return self._copy_dir

    def remove_temp_dir(self):
        """Delete the directory this browser's database copies were made in.

        Only the directory copy_dir() created is removed. If nothing was copied, there is
        nothing to delete.
        """
        if self._copy_dir is None:
            return
        copy_dir, self._copy_dir = self._copy_dir, None
        log.info(f'Deleting temporary directory {copy_dir}')
        try:
            shutil.rmtree(copy_dir)
        except Exception as e:
            log.error(f'Exception deleting temporary directory {copy_dir}: {e}')

    def describe_open_failure(self, default='could not be opened'):
        """Why the last database open failed, for a parser to attach to an unparsed source.

        Without this a parser can only say "could not be opened" while the actual reason
        ("file is not a database", "database disk image is malformed") sits in a separate
        line written by a different module.
        """
        if self.last_open_failure:
            return self.last_open_failure[1]
        return default

    def outside_links(self, path):
        """Links at, above or inside `path` that lead out of the evidence."""
        if path not in self._outside_links:
            unreadable = []
            self._outside_links[path] = utils.outside_links(path, self.evidence_roots, unreadable)
            self._unreadable_folders[path] = unreadable
        return self._outside_links[path]

    def unreadable_folders(self, path):
        """(folder, error) for each folder at or inside `path` that can't be listed."""
        self.outside_links(path)
        return self._unreadable_folders[path]

    def collection_sizes(self):
        """{collection name: current size} for everything a parser can deliver into.

        Used by the driver to reconcile what a parser *reported* against what it
        actually contributed. A count is derived from a list the parser built; the
        records reach output through a separate `extend`. Those two can disagree --
        a misplaced return, an early exit, a lost extend -- and the count alone gives
        no hint, because it is right.
        """
        sizes = {}
        for name in RESULT_COLLECTIONS:
            value = getattr(self, name, None)
            if value is None:
                continue
            if isinstance(value, dict):
                # e.g. installed_extensions is {'data': [...]}
                data = value.get('data')
                sizes[name] = len(data) if isinstance(data, list) else len(value)
                continue
            try:
                sizes[name] = len(value)
            except TypeError:
                continue
        return sizes

    def record_artifact(self, key, label=None, count=None, status=None,
                        unparsed_sources=None, unparsed_records=None, detail=None):
        """Record what one artifact produced in this profile.

        Called by ``ProcessingDisplay.run()``, which is the only writer. Fields left
        as None are not overwritten, so a later call can add to an existing record.
        """
        result = self.artifact_results.get(key)
        if result is None:
            result = self.artifact_results[key] = ArtifactResult(key)
        if label is not None:
            result.label = label
        if count is not None:
            result.count = count
        if status is not None:
            result.status = status
        if unparsed_sources is not None:
            result.unparsed_sources = unparsed_sources
        if unparsed_records is not None:
            result.unparsed_records = unparsed_records
        if detail is not None:
            result.detail = detail
        return result

    # The three mappings below are derived from `artifact_results`, which is the single
    # source of truth. They are read-only on purpose: they used to be three independent
    # dicts that parsers wrote into directly, and nothing kept their keys in step.

    @property
    def artifacts_counts(self):
        """{artifact key: record count} for artifacts that produced a count."""
        return {k: r.count for k, r in self.artifact_results.items() if r.count is not None}

    @property
    def artifacts_display(self):
        """{artifact key: human-readable label}."""
        return {k: r.label for k, r in self.artifact_results.items() if r.label is not None}

    @property
    def artifacts_status(self):
        """{artifact key: 'failed'|'skipped'} for artifacts that produced no count."""
        return {k: r.status for k, r in self.artifact_results.items() if r.status is not None}

    @staticmethod
    def format_processing_output(name, items):
        width = 80
        left_side = width*0.55
        count = '{:>7}'.format(str(items))
        pretty_name = "{name:>{left_width}}:{count:^{right_width}}" \
            .format(name=name, left_width=int(left_side), count=' '.join(['[', count, ']']),
                    right_width=(width - int(left_side)-2))
        return pretty_name

    def processing_display(self, group_order):
        """Return the grouped progress display for use as a context manager.

        ``group_order`` is this browser's own ordered list of group labels. The
        browser's ``process()`` keeps full ownership of file-presence gating and
        which parsers run; this only drives the shared presentation. Which display
        follows ``progress_mode``: the live table, plain lines, or none. See
        ``ProcessingDisplay``.
        """
        return PROCESSING_DISPLAYS[self.progress_mode](self, group_order)

    @staticmethod
    def format_profile_path(profile_path):
        if len(profile_path) > 68:
            profile_path = "...{}".format(profile_path[-65:])
        return "\n    Profile: {}".format(profile_path)

    def build_structure(self, path, database):

        if database not in list(self.structure.keys()):
            self.structure[database] = {}

            # Copy and connect to copy of SQLite DB
            conn = utils.open_sqlite_db(self, path, database)
            if not conn:
                # No artifact result is recorded here: this is schema probing, not a
                # parse. Whichever parser needs this database will report its own
                # failure, under its own key.
                return
            try:
                cursor = conn.cursor()

                # Find the names of each table in the db
                try:
                    cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
                    tables = cursor.fetchall()
                except sqlite3.OperationalError as e:
                    # Skip this file for version detection rather than ending the run; the
                    # parser that reads it reports its own failure.
                    log.error(f' - Could not query {database} in {path} ({e}). If the browser is '
                              'running with this profile open, close it and try again.')
                    return
                except:
                    log.error(f' - Could not query {database} in {path}')
                    return

                # For each table, find all the columns in it
                for table in tables:
                    # cursor.execute('PRAGMA table_info({})'.format(str(table[0])))
                    cursor.execute('PRAGMA table_info({})'.format(table['name']))
                    columns = cursor.fetchall()

                    # Create a dict of lists of the table/column names
                    # self.structure[database][str(table[0])] = []
                    self.structure[database][table['name']] = []
                    for column in columns:
                        self.structure[database][table['name']].append(column['name'])

                # The schema version Chrome recorded in the meta table (sql::MetaTable). Only the
                # 'version' row is read; other rows can hold binary sync state.
                if 'meta' in self.structure[database]:
                    try:
                        cursor.execute("SELECT value FROM meta WHERE key = 'version'")
                        row = cursor.fetchone()
                        if row:
                            self.schema_versions[database] = int(row['value'])
                    except (sqlite3.Error, TypeError, ValueError) as e:
                        log.debug(f' - Could not read the schema version of {database}: {e}')
            finally:
                conn.close()

    @staticmethod
    def dict_factory(cursor, row):
        d = {}
        for idx, col in enumerate(cursor.description):
            d[col[0]] = row[idx]
        return d

    def get_clean_hostnames(self):
        hostnames = set()
        for artifact in self.parsed_artifacts:
            # A URL read from SQLite can be bytes (not valid UTF-8) or a number in a
            # damaged database; it has no hostname to read.
            if not isinstance(artifact, self.HistoryItem) or not isinstance(artifact.url, str) or not artifact.url:
                continue

            # Some artifact "URLs", often parsed from Preferences, are two
            # origins combined, so split them into two.
            # Example from Preferences (3pcd_heuristics_grants):
            #   "https://[*.]lnkd.in,https://[*.]linkedin.com"
            # Many other URLs have a comma in them, so a later piece is only used if it is a
            # URL too: the rest of "https://a.example/?ids=1,sy4z,x.5" names no hosts.
            first, *others = artifact.url.split(',')

            # A cookie's "URL" is its host and path (".example.com/", "www.example.com/a"),
            # with no scheme, which urllib reads as a path and returns no hostname for.
            if _BARE_HOST_RE.match(first):
                first = 'https://' + first.removeprefix('.')

            for artifact_url in (first, *(other for other in others if '://' in other)):
                # urllib (rightly) won't parse the wildcard in some Preferences "URLs".
                # Example (cookie_controls_metadata): "https://[*.]example.com"
                for prefix in ('https://[*.]', 'http://[*.]'):
                    if artifact_url.startswith(prefix):
                        artifact_url = 'https://' + artifact_url[len(prefix):]

                try:
                    hostname = urllib.parse.urlparse(artifact_url).hostname
                except ValueError as e:
                    log.warning(f'Error when parsing domain from {artifact_url}; {e}')
                    continue

                # Some URLs don't have a domain, like local PDF files
                if hostname:
                    hostnames.add(hostname)
        return hostnames

    def build_md5_hash_list_of_origins(self):
        domains = self.get_clean_hostnames()
        for domain in domains:
            self.origin_hashes[hashlib.md5(domain.encode()).hexdigest()] = domain

    def get_extension_name_from_id(self, extension_id):
        if self.installed_extensions and self.installed_extensions.get('data'):
            for extension in self.installed_extensions['data']:
                if extension.ext_id == extension_id:
                    if extension.name:
                        return extension.name
                    # Unpacked extensions cache no manifest in Secure Prefs, so the name
                    # often isn't recoverable from the profile alone — surface the source
                    # path instead (the lead an examiner needs to recover the name).
                    if getattr(extension, 'path', None):
                        return f"<unpacked - {extension.path}>"
                    return extension.name
            return "<Extension not found - may have been uninstalled>"
        return "<Unable to parse installed extensions>"

    class HistoryItem(object):
        # The engine family whose parser made this record: 'Chrome' for every Chromium
        # browser, 'Firefox' for Firefox and Tor. The JSONL encoder names data_type and
        # source_long from it. A class attribute, so it is not written as a field.
        browser_family = 'Chrome'

        def __init__(self, item_type, timestamp, profile, url=None, name=None, value=None, interpretation=None):
            self.row_type = item_type
            self.timestamp = timestamp
            self.profile = profile
            self.url = url
            self.name = name
            self.value = value
            self.interpretation = interpretation
            self.source_item = None

        def __lt__(self, other):
            # An item with no timestamp sorts after everything that has one.
            if self.timestamp is None or other.timestamp is None:
                return timeline_sort_key(self) < timeline_sort_key(other)

            if not self.timestamp.tzinfo and other.timestamp.tzinfo:
                log.warning(f'{self} missing tzinfo; using tzinfo from {other} during sort')
                self.timestamp = self.timestamp.replace(tzinfo=other.timestamp.tzinfo)
            elif self.timestamp.tzinfo and not other.timestamp.tzinfo:
                log.warning(f'{other} missing tzinfo; using tzinfo from {self} during sort')
                other.timestamp = other.timestamp.replace(tzinfo=self.timestamp.tzinfo)

            # By instant: one zone's clock readings repeat when clocks go back.
            return utc_instant(self.timestamp) < utc_instant(other.timestamp)

        def __iter__(self):
            return iter(self.__dict__)

    class URLItem(HistoryItem):
        def __init__(
                self, profile, visit_id, url, title, visit_time, last_visit_time, visit_count, typed_count, from_visit,
                transition, hidden, favicon_id, indexed=None, visit_duration=None, visit_source=None,
                transition_friendly=None, is_known_to_sync=None, originator_cache_guid=None, opener_visit=None,
                category_ids=None, entity_ids=None,
                response_code=None, tab_id=None, window_id=None, url_id=None):
            super(WebBrowser.URLItem, self).__init__('url', timestamp=visit_time, profile=profile, url=url, name=title)
            self.profile = profile
            self.url = url
            self.title = title
            self.visit_time = visit_time
            self.last_visit_time = last_visit_time
            self.visit_count = visit_count
            self.typed_count = typed_count
            self.transition = transition
            self.hidden = hidden
            self.favicon_id = favicon_id
            self.indexed = indexed
            self.visit_id = visit_id
            self.from_visit = from_visit
            self.visit_duration = visit_duration
            self.visit_source = visit_source
            self.transition_friendly = transition_friendly
            self.is_known_to_sync = is_known_to_sync
            self.originator_cache_guid = originator_cache_guid
            self.opener_visit = opener_visit
            self.category_ids = category_ids
            self.entity_ids = entity_ids
            self.categories_str = None
            self.entities_str = None
            self.cluster_str = None
            self.response_code = response_code
            self.tab_id = tab_id
            self.window_id = window_id
            self.url_id = url_id
            # Set by Chrome.apply_sync_states from the sync metadata in the same file.
            self.sync_state = None

    class FaviconPageItem(HistoryItem):
        """One page URL from Chrome's Favicons database, with the icons stored for it.

        Not a URLItem: the database says an icon was stored for the page, not that the
        page was visited. The timestamp is the icon's, which other pages can share.
        """
        def __init__(self, profile, url, icon_urls=None, icon_types=None, page_url_type=None,
                     last_updated=None, last_requested=None, unreadable_times=None, interpretation=None):
            # Chrome sets last_updated on an icon stored by a visit, and last_requested on
            # one it fetched on demand, so normally only one of them is there.
            self.time_source = ('icon last_updated' if last_updated is not None
                                else 'icon last_requested' if last_requested is not None else None)
            super(WebBrowser.FaviconPageItem, self).__init__(
                'url (from favicons)', timestamp=last_updated if last_updated is not None else last_requested,
                profile=profile, url=url,
                value=self.summary(self.time_source, icon_urls, icon_types, page_url_type, unreadable_times),
                interpretation=interpretation)
            self.icon_urls = icon_urls or None
            self.icon_types = icon_types or None
            self.page_url_type = page_url_type
            self.last_updated = last_updated
            self.last_requested = last_requested
            self.unreadable_times = unreadable_times or None

        @staticmethod
        def summary(time_source, icon_urls, icon_types, page_url_type, unreadable_times):
            """The row's fields on one line, for outputs with a single value column.

            For example: timestamp=icon last_updated, icon_types=favicon,
            icon_urls=https://example.com/favicon.ico. Labeled with the JSONL field names.
            An icon kept inline as a data: URL is shortened here; the field has all of it.
            """
            def shorten(icon_url):
                if isinstance(icon_url, str) and icon_url.startswith('data:') and len(icon_url) > 100:
                    return f'{icon_url.split(",", 1)[0][:60]},... ({len(icon_url)} characters)'
                return str(icon_url)

            parts = [f'timestamp={time_source or "none recorded"}']
            if page_url_type is not None:
                parts.append(f'page_url_type={page_url_type}')
            if icon_types:
                parts.append(f'icon_types={" ".join(icon_types)}')
            if icon_urls:
                parts.append(f'icon_urls={" ".join(shorten(icon_url) for icon_url in icon_urls)}')
            if unreadable_times:
                parts.append(f'unreadable_times={unreadable_times!r}')
            return ', '.join(parts)

    class CacheItem(HistoryItem):
        """One cache entry, in the shape every cache parser fills (#337).

        A record used to carry the reader's own CacheKey and CachedMetadata objects,
        written to JSONL as whatever they serialized to: on one profile 300 MB, nearly
        all TLS certificates as Python bytes text. The facts worth keeping are fields
        here instead, and every parser sets the ones its cache records:

        - cache_key: the key the cache stores the entry under, as a string.
        - isolation_key_top_frame_site, isolation_key_variable_part: Chrome's network
          isolation key, which partitions the cache by the site a request was made from.
        - http_status: the response's status line, e.g. 'HTTP/1.1 200'.
        - server_ip, server_port: the address the response came from.
        - response_time: when the response arrived; the record's timestamp is when it
          was requested.
        - cert_sha256: SHA-256 fingerprints of the certificate chain, leaf first.

        The headers and body stay on the record for the work done after parsing (data
        summary, body hash, ETag checks), as `metadata` and `data`. They are held under
        private names, which the JSONL encoder does not write.
        """

        def __init__(
                self, profile, url, title, request_time, locations, cache_key=None,
                metadata=None, data=None):
            super(WebBrowser.CacheItem, self).__init__('cache', timestamp=request_time, profile=profile, url=url, name=title)
            self.profile = profile
            self.url = url
            self.title = title
            self.locations = locations
            self.cache_key = cache_key
            self.isolation_key_top_frame_site = None
            self.isolation_key_variable_part = None
            self.http_status = None
            self.server_ip = None
            self.server_port = None
            self.response_time = None
            self.cert_sha256 = None
            self._metadata = metadata
            self._data = data
            self.data_summary = None
            self.http_headers_str = None
            self.etag = None
            self.last_modified = None
            self.body_sha256 = None
            self.encoded_md5 = None  # MD5 of a compressed body as sent
            # Decoded from the ETag by AnalysisSession.apply_etag_analysis.
            self.etag_format = None
            self.etag_modified = None
            self.etag_size = None
            self.etag_notes = None

        @property
        def metadata(self):
            """The reader's response metadata (headers and the rest), or None."""
            return self._metadata

        @property
        def data(self):
            """The cached body as bytes, decoded where its encoding allowed, or None."""
            return self._data

        def create_data_summary(self):
            if not self.data:
                return "<no data>"

            if not self.metadata:
                return f"{len(self.data)} bytes"

            return f"{(self.metadata.get_attribute('content-type') or ['not specified'])[0]} ({len(self.data)} bytes)"

        def hash_body(self, was_decompressed=False):
            """Hash the cached response body, unless those bytes are still encoded.

            The digest is worth recording because it identifies the resource, so a cached
            copy can be matched against a file recovered anywhere else. Chrome's HTTP
            cache stores a body as it arrived and ccl decodes it per content-encoding, but
            returns the compressed bytes when that fails. Hashing those would give the
            digest of a gzip stream, indistinguishable in the output from a digest of the
            resource and matching nothing, so no hash is recorded for them.
            """
            if not self.data:
                return

            if not self.metadata:
                # Headers are what say whether these bytes are the resource or a
                # still-encoded copy of it. Without them that cannot be established, and
                # a digest that cannot be said to identify the resource is worse than
                # none: it sits in the same column as every other one, looks equally
                # authoritative, and silently fails to match.
                return

            declared_encoding = (
                self.metadata.get_attribute('content-encoding') or [''])[0].strip()
            if declared_encoding and not was_decompressed:
                return

            self.body_sha256 = hashlib.sha256(self.data).hexdigest()

        def stringify_http_headers(self):
            if not self.metadata:
                # No metadata means the headers were never recovered, which is not the
                # same as a response that carried none. '{}' would assert the latter, so
                # the field is left empty.
                self.http_headers_str = ''
                return

            self.http_headers_str = utils.format_http_headers(
                self.metadata.http_header_attributes)

    class DownloadItem(HistoryItem):
        def __init__(
                self, profile, download_id, url, received_bytes, total_bytes, state, full_path=None, start_time=None,
                end_time=None, target_path=None, current_path=None, opened=None, danger_type=None,
                interrupt_reason=None, etag=None, last_modified=None, chain_index=None, interrupt_reason_friendly=None,
                danger_type_friendly=None, state_friendly=None, status_friendly=None,
                guid=None, hash=None, http_method=None, referrer=None, site_url=None, tab_url=None,
                tab_referrer_url=None, mime_type=None, original_mime_type=None, last_access_time=None,
                transient=None, by_ext_id=None, by_ext_name=None, by_web_app_id=None,
                embedder_download_data=None, download_source=None, url_chain=None,
                request_headers=None, fetched_via_service_worker=None, storage_partition=None):
            super(WebBrowser.DownloadItem, self).__init__('download', timestamp=start_time, profile=profile, url=url)
            self.profile = profile
            self.download_id = download_id
            self.url = url
            self.received_bytes = received_bytes
            self.total_bytes = total_bytes
            self.state = state
            self.full_path = full_path
            self.start_time = start_time
            self.end_time = end_time
            self.target_path = target_path
            self.current_path = current_path
            self.opened = opened
            self.danger_type = danger_type
            self.interrupt_reason = interrupt_reason
            self.etag = etag
            self.last_modified = last_modified
            # Decoded from the ETag by AnalysisSession.apply_etag_analysis.
            self.etag_format = None
            self.etag_modified = None
            self.etag_size = None
            self.etag_notes = None
            self.chain_index = chain_index
            self.interrupt_reason_friendly = interrupt_reason_friendly
            self.danger_type_friendly = danger_type_friendly
            self.state_friendly = state_friendly
            self.status_friendly = status_friendly
            # Additional columns present in newer History `downloads` schemas (see the
            # column->version map in get_downloads).
            self.guid = guid
            self.hash = hash
            self.http_method = http_method
            self.referrer = referrer
            self.site_url = site_url
            self.tab_url = tab_url
            self.tab_referrer_url = tab_referrer_url
            self.mime_type = mime_type
            self.original_mime_type = original_mime_type
            self.last_access_time = last_access_time
            self.transient = transient
            self.by_ext_id = by_ext_id
            self.by_ext_name = by_ext_name
            self.by_web_app_id = by_web_app_id
            self.embedder_download_data = embedder_download_data
            # How the download was triggered (download_pb.DownloadSource); only available
            # from shared_proto_db's ukm_info, not the History downloads table.
            self.download_source = download_source
            # shared_proto_db-only extras (not in the History downloads table):
            self.url_chain = url_chain                          # full redirect chain (list)
            self.request_headers = request_headers              # outbound HTTP headers (dict)
            self.fetched_via_service_worker = fetched_via_service_worker
            self.storage_partition = storage_partition          # non-default partition (extension/isolated)

    class CookieItem(HistoryItem):
        def __init__(self, profile, host_key, path, name, value, creation_utc, last_access_utc, secure, http_only,
                     persistent=None, has_expires=None, expires_utc=None, priority=None, top_frame_site_key=None,
                     last_update_utc=None):
            super(WebBrowser.CookieItem, self).__init__(
                'cookie', timestamp=creation_utc, profile=profile, url=host_key, name=name, value=value)
            self.profile = profile
            self.host_key = host_key
            self.path = path
            self.name = name
            self.value = value
            self.creation_utc = creation_utc
            self.last_access_utc = last_access_utc
            self.last_update_utc = last_update_utc
            self.secure = secure
            self.httponly = http_only
            self.persistent = persistent
            self.has_expires = has_expires
            self.expires_utc = expires_utc
            self.priority = priority
            self.top_frame_site_key = top_frame_site_key

    class AutofillItem(HistoryItem):
        def __init__(self, profile, date_created, name, value, count):
            super(WebBrowser.AutofillItem, self).__init__(
                'autofill', timestamp=date_created, profile=profile, name=name, value=value)
            self.profile = profile
            self.date_created = date_created
            self.name = name
            self.value = value
            self.count = count

    class OmniboxPredictionItem(HistoryItem):
        """One Network Action Predictor row: text typed in the omnibox and a URL suggested for it.

        The table records no time, so the timestamp is always None and the row sorts after
        every timed row in the Timeline.
        """
        def __init__(self, profile, user_text, url, number_of_hits, number_of_misses, interpretation=None):
            # A NULL count is left out rather than shown as 0, which would be a recorded count.
            counts = [f'{label}: {count}' for label, count in
                      (('hits', number_of_hits), ('misses', number_of_misses)) if count is not None]
            super(WebBrowser.OmniboxPredictionItem, self).__init__(
                'omnibox (prediction)', timestamp=None, profile=profile, url=url, name=user_text,
                value=', '.join(counts) or None, interpretation=interpretation)
            self.user_text = user_text
            self.number_of_hits = number_of_hits
            self.number_of_misses = number_of_misses

    class BookmarkItem(HistoryItem):
        def __init__(self, profile, date_added, name, url, parent_folder, sync_transaction_version=None,
                     bookmark_id=None):
            super(WebBrowser.BookmarkItem, self).__init__(
                'bookmark', timestamp=date_added, profile=profile, name=name, value=parent_folder)
            self.profile = profile
            self.date_added = date_added
            self.name = name
            self.url = url
            self.parent_folder = parent_folder
            self.sync_transaction_version = sync_transaction_version
            self.bookmark_id = bookmark_id
            # Set by Chrome.apply_sync_states from the sync metadata in the same file.
            self.sync_state = None

    class BookmarkFolderItem(HistoryItem):
        def __init__(self, profile, date_added, date_modified, name, parent_folder, sync_transaction_version=None,
                     bookmark_id=None):
            super(WebBrowser.BookmarkFolderItem, self).__init__(
                'bookmark folder', timestamp=date_added, profile=profile, name=name, value=parent_folder)
            self.profile = profile
            self.date_added = date_added
            self.date_modified = date_modified
            self.name = name
            self.parent_folder = parent_folder
            self.sync_transaction_version = sync_transaction_version
            self.bookmark_id = bookmark_id
            # Set by Chrome.apply_sync_states from the sync metadata in the same file.
            self.sync_state = None

    class TopSiteItem(HistoryItem):
        """One row of the Top Sites database: a site in Chrome's most-visited list.

        Only the oldest schema (v3, the `thumbnails` table) has a time; on later ones the
        timestamp is None and the row sorts after every timed row in the Timeline.

        That schema also holds "forced" URLs, which Chrome wanted a thumbnail of but which
        are not in the list. The time it asked, last_forced, goes on a row of its own.
        """
        def __init__(self, profile, url, title, rank, redirects=None, last_updated=None,
                     unreadable_last_updated=None, interpretation=None, forced=False,
                     last_forced=None, unreadable_last_forced=None):
            super(WebBrowser.TopSiteItem, self).__init__(
                'top site' if last_forced is None else 'top site (thumbnail requested)',
                timestamp=last_updated if last_forced is None else last_forced,
                profile=profile, url=url, name=title,
                value=self.summary(rank, redirects, unreadable_last_updated, forced, unreadable_last_forced),
                interpretation=interpretation)
            self.title = title
            self.rank = rank
            self.redirects = redirects
            self.last_updated = last_updated
            self.unreadable_last_updated = unreadable_last_updated
            self.forced = forced or None
            self.last_forced = last_forced
            self.unreadable_last_forced = unreadable_last_forced

        @staticmethod
        def summary(rank, redirects, unreadable_last_updated=None, forced=False, unreadable_last_forced=None):
            """The row's fields on one line, for outputs with a single value column.

            For example: rank=0, redirects=https://gmail.com/ https://mail.google.com/mail/.
            Labeled with the JSONL field names. A rank of -1 (a URL not yet ranked, or a
            forced one) says so.
            A rank that is not an integer (a REAL or TEXT in a damaged database) is shown
            as Python writes it, quotes and all, so the rest of the row is still kept.
            """
            parts = []
            if isinstance(rank, int) and not isinstance(rank, bool):
                parts.append(f'rank={rank}' + (
                    '' if rank != -1 else ' (forced)' if forced else ' (unranked)'))
            elif rank is not None:
                parts.append(f'rank={rank!r}')
            if redirects is not None:
                parts.append(f'redirects={redirects}')
            if unreadable_last_updated is not None:
                parts.append(f'unreadable_last_updated={unreadable_last_updated!r}')
            if unreadable_last_forced is not None:
                parts.append(f'unreadable_last_forced={unreadable_last_forced!r}')
            return ', '.join(parts) or None

    class NtpCustomLinkItem(HistoryItem):
        """One user-managed ("My shortcuts") tile on the New Tab Page, from Preferences.

        Preferences records no time for these, so the timestamp is always None.
        custom_links_visible and shortcuts_auto_removal_disabled are the ntp.* prefs of
        the same name, kept on desktop rows only.
        """
        def __init__(self, profile, url, title, list_index, is_most_visited, pref_name,
                     custom_links_visible=None, shortcuts_auto_removal_disabled=None, interpretation=None):
            super(WebBrowser.NtpCustomLinkItem, self).__init__(
                'ntp custom link', timestamp=None, profile=profile, url=url, name=title,
                value=self.summary(list_index, is_most_visited, pref_name, custom_links_visible,
                                   shortcuts_auto_removal_disabled),
                interpretation=interpretation)
            self.title = title
            self.list_index = list_index
            self.is_most_visited = is_most_visited
            self.pref_name = pref_name
            self.custom_links_visible = custom_links_visible
            self.shortcuts_auto_removal_disabled = shortcuts_auto_removal_disabled

        @staticmethod
        def summary(list_index, is_most_visited, pref_name, custom_links_visible,
                    shortcuts_auto_removal_disabled):
            """The row's fields on one line, for outputs with a single value column.

            For example: list_index=0, is_most_visited=true, pref_name=custom_links.list,
            custom_links_visible=false. Labeled with the JSONL field names; values read
            from Preferences are written as JSON writes them. A missing field is left out.
            """
            parts = [f'list_index={list_index}']
            if is_most_visited is not None:
                parts.append(f'is_most_visited={json.dumps(is_most_visited)}')
            parts.append(f'pref_name={pref_name}')
            for name, field in (('custom_links_visible', custom_links_visible),
                                ('shortcuts_auto_removal_disabled', shortcuts_auto_removal_disabled)):
                if field is not None:
                    parts.append(f'{name}={json.dumps(field)}')
            return ', '.join(parts)

    class BrowserExtension(object):
        # Extension details that Hindsight does not read for this browser at all. The
        # Extensions worksheet names them, so that a missing row is not taken to mean
        # the extension has none, and the JSONL and SQLite writers add it to each record.
        not_parsed = ()

        # See HistoryItem.browser_family.
        browser_family = 'Chrome'

        def __init__(self, profile, ext_id, name, description, version, permissions, manifest,
                     on_disk=False, in_secure_prefs=False, install_time=None, update_time=None,
                     location=None, state=None, from_webstore=None, was_installed_by_default=None,
                     granted_scriptable_host=None, withholding_scriptable_host=None,
                     runtime_granted_scriptable_host=None, content_scripts=None):
            self.profile = profile
            self.ext_id = ext_id
            self.name = name
            self.description = description
            self.version = version
            # Manifest-declared permissions. Chrome stores the parsed manifest list
            # (or None); Firefox stores a compact JSON-string summary. Serialized to
            # a string only at the SQLite output boundary.
            self.permissions = permissions
            self.manifest = manifest
            # Presence: whether the extension was found unpacked on disk (Extensions/<id>/),
            # registered in Secure Preferences or Preferences (extensions.settings.<id>), or
            # more than one of them.
            self.on_disk = on_disk
            self.in_secure_prefs = in_secure_prefs
            self.in_preferences = False
            # Fields sourced from Secure Preferences (extensions.settings.<id>)
            self.install_time = install_time
            # What install_time is the time of: 'installed', or 'installed or updated' for
            # older versions of Chrome. None if the browser has only one kind.
            self.install_time_event = None
            self.update_time = update_time
            self.location = location
            self.state = state
            # Source folder for unpacked (developer-mode) extensions. Such extensions
            # cache no manifest in Secure Preferences — only this path to the live
            # source dir — so name/version often can't be resolved from the profile alone.
            self.path = None
            self.from_webstore = from_webstore
            self.was_installed_by_default = was_installed_by_default
            # Host scope the extension can actually inject content scripts into
            self.granted_scriptable_host = granted_scriptable_host or []
            self.withholding_scriptable_host = withholding_scriptable_host or []
            self.runtime_granted_scriptable_host = runtime_granted_scriptable_host or []
            # API permissions actually granted / withheld / granted at runtime
            # (Secure Preferences granted_permissions.api etc.), which can differ
            # from the manifest-declared set above.
            self.granted_api = []
            self.withholding_api = []
            self.runtime_granted_api = []
            # Host scope for cross-origin API access (fetch/XHR from extension
            # contexts) — 'explicit_host', distinct from scriptable_host (injection).
            self.granted_explicit_host = []
            self.withholding_explicit_host = []
            self.runtime_granted_explicit_host = []
            # List of declared content script blocks (from the manifest)
            self.content_scripts = content_scripts or []
            # Dynamically registered scripts from the 'Extension Scripts' StateStore
            # (chrome.scripting.registerContentScripts / chrome.userScripts), normalized
            # to the same shape as content_scripts with an added 'kind' tag.
            self.dynamic_scripts = []
            # Dynamic scripts carved from superseded / deleted LevelDB records that are no
            # longer in the current live set (registered at some point, then removed). May
            # be partial if recovered from a truncated record.
            self.historical_dynamic_scripts = []

        @property
        def source(self):
            """Human-readable presence indicator used in reporting."""
            found_in = [name for name, found in (
                ('Disk', self.on_disk), ('Secure Prefs', self.in_secure_prefs),
                ('Preferences', self.in_preferences)) if found]
            if not found_in:
                return 'Unknown'
            return ' + '.join(found_in) if len(found_in) > 1 else f'{found_in[0]} only'

    class LoginItem(HistoryItem):
        def __init__(self, profile, date_created, url, name, value, count, interpretation, login_id=None):
            super(WebBrowser.LoginItem, self).__init__(
                'login', timestamp=date_created, profile=profile, url=url, name=name, value=value)
            self.profile = profile
            self.date_created = date_created
            self.url = url
            self.name = name
            self.value = value
            self.count = count
            self.interpretation = interpretation
            self.login_id = login_id
            # Set by Chrome.apply_sync_states from the sync metadata in the same file.
            self.sync_state = None

    class OmniboxShortcutItem(HistoryItem):
        """One Shortcuts row: text typed in the omnibox, the suggestion chosen, and the URL it opened.

        The timestamp is the last time that suggestion was chosen for that text.
        """
        def __init__(self, profile, last_access_time, text, fill_into_edit, url, contents=None,
                     description=None, keyword=None, transition=None, match_type=None,
                     document_type=None, number_of_hits=None, interpretation=None):
            super(WebBrowser.OmniboxShortcutItem, self).__init__(
                'omnibox (shortcut)', timestamp=last_access_time, profile=profile, url=url, name=text,
                value=self.summary(text, fill_into_edit, description, keyword, match_type,
                                   document_type, number_of_hits),
                interpretation=interpretation)
            self.text = text
            self.fill_into_edit = fill_into_edit
            self.contents = contents
            self.description = description
            self.keyword = keyword
            self.transition = transition
            self.match_type = match_type
            self.document_type = document_type
            self.number_of_hits = number_of_hits

        @staticmethod
        def summary(text, fill_into_edit, description, keyword, match_type, document_type,
                    number_of_hits):
            """The row's fields on one line, for outputs with a single value column.

            For example: match_type=search-history, hits=3, keyword=google.com; text "link"
            -> fill_into_edit "linkedin"; description "Google Search".
            contents is left out: it is fill_into_edit as the dropdown displayed it (the same
            text, or the URL without its scheme, "www." or trailing slash), and stays a field
            of its own. A NULL field is left out. So is an empty keyword or description
            (Chrome stores an empty keyword on every non-search row); the fields themselves
            keep the empty string. An empty text or fill_into_edit is still shown as "".
            """
            # Labeled with the JSONL field names, so each part can be traced to its field.
            head = [part for part in (
                f'match_type={match_type}' if match_type is not None else None,
                f'hits={number_of_hits}' if number_of_hits is not None else None,
                f'keyword={keyword}' if keyword else None,
                f'document_type={document_type}' if document_type is not None else None,
            ) if part is not None]
            typed = [f'{name} "{field}"' for name, field in
                     (('text', text), ('fill_into_edit', fill_into_edit)) if field is not None]
            sections = [', '.join(head), ' -> '.join(typed)]
            if description:
                sections.append(f'description "{description}"')
            return '; '.join(section for section in sections if section) or None

    class PreferenceItem(HistoryItem):
        def __init__(self, profile, url, timestamp, key, value, interpretation):
            super(WebBrowser.PreferenceItem, self).__init__(
                'preference', timestamp=timestamp, profile=profile, name=key, value=value)
            self.profile = profile
            self.url = url
            self.timestamp = timestamp
            self.key = key
            self.value = value
            self.interpretation = interpretation

    class SiteSetting(HistoryItem):
        def __init__(self, profile, url, timestamp, key, value, interpretation):
            super(WebBrowser.SiteSetting, self).__init__(
                'site setting', timestamp=timestamp, profile=profile, name=key, value=value)
            self.profile = profile
            self.url = url
            self.timestamp = timestamp
            self.key = key
            self.value = value
            self.interpretation = interpretation

    class MediaItem(HistoryItem):
        def __init__(
                self, profile, url, title, last_updated, position=None, media_duration=None,
                source_title=None, watch_time=None, has_video=None, has_audio=None):
            super(WebBrowser.MediaItem, self).__init__(
                'media', timestamp=last_updated, profile=profile, url=url, name=title)
            self.profile = profile
            self.url = url
            self.title = title
            self.last_updated = last_updated
            self.position = position
            self.media_duration = media_duration
            self.source_title = source_title
            self.watch_time = watch_time
            self.has_video = has_video
            self.has_audio = has_audio

    class SessionItem(HistoryItem):
        def __init__(
                self, profile, url, title, timestamp, session_id=None, nav_index=None,
                transition_type=None, transition_type_raw=None, referrer_url=None,
                original_request_url=None, http_status=None, has_post_data=None,
                source_path=None, page_state=None):
            super(WebBrowser.SessionItem, self).__init__(
                'session (navigation)', timestamp=timestamp, profile=profile, url=url,
                name=title, value=transition_type)
            self.profile = profile
            self.url = url
            self.title = title
            self.session_id = session_id
            self.nav_index = nav_index
            self.transition_type = transition_type
            self.transition_type_raw = transition_type_raw
            self.referrer_url = referrer_url
            self.original_request_url = original_request_url
            self.http_status = http_status
            self.has_post_data = has_post_data
            self.source_path = source_path
            self.page_state = page_state

        def decode_transition(self, versions=None):
            self.transition_type = utils.decode_page_transition(self.transition_type_raw, versions)

    class StorageItem(object):
        # The engine family whose parser made this record: 'Chrome' for every Chromium
        # browser, 'Firefox' for Firefox and Tor. The JSONL encoder names data_type and
        # source_long from it. A class attribute, so it is not written as a field.
        browser_family = 'Chrome'

        def __init__(self, item_type, profile, origin, key, value=None, seq=None, state=None, source_path=None,
                     last_modified=None, interpretation=None, file_exists=None, file_size=None, magic_results=None,
                     file_sha256=None):
            self.row_type = item_type
            self.profile = profile
            self.origin = origin
            self.key = key
            self.value = value
            self.seq = seq
            self.state = state
            self.source_path = source_path
            self.last_modified = last_modified
            self.interpretation = interpretation
            self.file_exists = file_exists
            self.file_size = file_size
            self.magic_results = magic_results
            self.file_sha256 = file_sha256

        def __lt__(self, other):
            return self.origin < other.origin

        def __iter__(self):
            return iter(self.__dict__)

    class ExtensionStorageItem(StorageItem):
        def __init__(self, profile, extension_id, key, value, extension_name=None, seq=None, state=None, source_path=None, offset=None, was_compressed=None):
            super(WebBrowser.ExtensionStorageItem, self).__init__(
                item_type='extension storage', profile=profile, origin=extension_id, key=key, value=value, seq=seq, state=state, source_path=source_path
            )
            self.profile = profile
            self.extension_id = extension_id
            self.extension_name = extension_name
            self.key = key
            self.value = value
            self.seq = seq
            self.state = state
            self.source_path = source_path
            self.offset = offset
            self.was_compressed = was_compressed

    class SyncDataItem(object):
        # The engine family whose parser made this record: 'Chrome' for every Chromium
        # browser, 'Firefox' for Firefox and Tor. The JSONL encoder names data_type and
        # source_long from it. A class attribute, so it is not written as a field.
        browser_family = 'Chrome'

        def __init__(
                self, profile, key, value, row_type='sync data', interpretation=None, source_path=None,
                offset=None, seq=None, state=None, file_type=None, sync_state=None, refers_to=None):
            self.row_type = row_type
            self.profile = profile
            self.key = key
            self.value = value
            self.interpretation = interpretation
            self.source_path = source_path
            self.offset = offset
            self.seq = seq
            self.state = state
            self.file_type = file_type
            # For an entity's metadata: its state (see Chrome.sync_entity_state), and the
            # record its storage key names in the same file, such as a login or a visit.
            self.sync_state = sync_state
            self.refers_to = refers_to

    class LocalStorageItem(StorageItem):
        def __init__(self, profile, origin, key, value, seq, state, source_path, last_modified=None):
            """

            :param profile: The path to the browser profile this item is part of.
            :param origin: The web origin this LocalStorage item belongs to.
            :param key: The key of the LocalStorage item.
            :param value: The value of the LocalStorage item. It will be rendered in UTF-16 if possible; if not, it
            will be shown as a string repr of bytes.
            :param seq: The sequence number of the key.
            :param state: The state of the record (live or deleted).
            :param source_path: The path to the source of the record.
            :param last_modified: Approximation of time content under this origin was last modified.
            If the LocalStorage items were stored in SQLite, this timestamp is when that SQLite file was last modified.
            This means copying the file or otherwise altering the LocalStorage SQLite file's metadata will change this
            value.
            If the LocalStorage items were stored in LevelDB, this will be blank.
            """
            super(WebBrowser.LocalStorageItem, self).__init__(
                'local storage', profile=profile, origin=origin, key=key, value=value, seq=seq, state=state,
                source_path=source_path, last_modified=last_modified)
            self.profile = profile
            self.origin = origin
            self.key = key
            self.value = value
            self.seq = seq
            self.state = state
            self.source_path = source_path
            self.last_modified = last_modified

    class SessionStorageItem(StorageItem):
        def __init__(self, profile, origin, key, value, seq, state, source_path):
            """

            :param profile: The path to the browser profile this item is part of.
            :param origin: The web origin this SessionStorage item belongs to.
            :param key: The key of the SessionStorage item.
            :param value: The value of the SessionStorage item (rendered in UTF-16).
            :param seq: The sequence number of the key.
            :param state: The state of the record (live or deleted).
            :param source_path: The path to the source of the record.
            """
            super(WebBrowser.SessionStorageItem, self).__init__(
                'session storage', profile=profile, origin=origin, key=key, value=value, seq=seq, state=state,
                source_path=source_path)
            self.profile = profile
            self.origin = origin
            self.key = key
            self.value = value
            self.seq = seq
            self.state = state
            self.source_path = source_path

    class IndexedDBItem(StorageItem):
        # Distinguishes "the parser supplied no value object" from "it supplied None".
        # Both render blank; the difference is only visible to callers via has_value_obj.
        _NO_VALUE_OBJ = object()

        # Class-level defaults so `value` still resolves on a record built without
        # __init__. The JSONL encoder must never raise: one exception there aborts the
        # whole file rather than the single record that was odd.
        _value_str = None
        _value_obj = _NO_VALUE_OBJ

        def __init__(self, profile, origin, key, value, seq, state, database, source_path,
                     object_store=None, key_type=None, key_raw=None, value_obj=_NO_VALUE_OBJ):
            """

            :param profile: The path to the browser profile this item is part of.
            :param origin: The web origin this IndexedDBItem item belongs to.
            :param key: The key of the IndexedDBItem item, rendered as a string.
            :param value: A pre-rendered string form of the value. Parsers normally leave
            this None and pass value_obj instead, so the value is rendered on demand; a
            string belongs here only when there is no object to keep (e.g. the record
            failed to deserialize).
            :param seq: The sequence number.
            :param state: The state of the record (Live or Deleted).
            :param database: The name of the IndexedDB database the record is part of.
            The object store is a separate field: the two used to be joined with a '.',
            which cannot be split back apart when a database name contains one.
            :param source_path: The path to the source of the record.
            :param object_store: The name of the object store within `database`.
            :param key_type: The IndexedDB type of the key ('String', 'Date', 'Array'...),
            where the parser knows it.
            :param key_raw: Hex of the key's raw bytes, where the parser has them. Hex and
            not bytes because the JSONL encoder renders bytes as UTF-8 with replacement
            characters, which would corrupt a binary key beyond recovery.
            :param value_obj: The deserialized value. Preferred over a rendered string so
            plugins receive the real structure rather than a re-parse of its repr. Holding
            both forms roughly doubles IndexedDB memory, so pass one or the other.
            """
            # Both must exist before super().__init__ assigns self.value, which now goes
            # through the property setter below.
            self._value_str = None
            self._value_obj = value_obj
            super(WebBrowser.IndexedDBItem, self).__init__(
                'indexeddb', profile=profile, origin=origin, key=key, value=value, seq=seq, state=state,
                source_path=source_path)
            self.profile = profile
            self.origin = origin
            self.key = key
            self.seq = seq
            self.state = state
            self.database = database
            self.object_store = object_store
            self.key_type = key_type
            self.key_raw = key_raw
            self.source_path = source_path

        @property
        def value(self):
            """The value, rendered as a string.

            Empty when no value was recovered. Otherwise rendered on demand so the
            deserialized object is the only copy held. Keeping
            the string alongside it costs roughly twice the memory of the object alone
            (measured on a 4,164-record profile: 21 MB of strings, 28 MB of objects,
            49 MB for both). Each output writer reads a row once. Anything that reads
            every row besides should use value_obj, since rendering them all takes
            longer than parsing them did on some profiles.
            """
            if self._value_str is not None:
                return self._value_str
            if self._value_obj is self._NO_VALUE_OBJ or self._value_obj is None:
                # Nothing was recovered, so the cell stays empty. ccl returns None both
                # for a record whose LevelDB entry carries no value bytes -- what a
                # deletion tombstone looks like, and the common case by far -- and for a
                # serialized JS null, and the two cannot be told apart from here.
                # Rendering Python's None put the literal string 'None' in the Value
                # column, which reads as recovered data and is indistinguishable from a
                # record whose value really is the string "None".
                return ''
            return self._render_value(self._value_obj)

        @value.setter
        def value(self, new_value):
            self._value_str = new_value

        @property
        def has_value_obj(self):
            """Whether the parser supplied a value object at all.

            False means the parser had nothing to give (no data blob, or a decode that
            failed). True with `value_obj` of None means the reader returned None, which
            is a deletion tombstone or a stored JS null -- it cannot distinguish those.
            Both render blank."""
            return self._value_obj is not self._NO_VALUE_OBJ

        @property
        def value_obj(self):
            """The deserialized value, for callers that need the structure rather than a
            rendering of it. None when the parser only had a string to give -- check
            `has_value_obj` to tell that apart from a stored null."""
            return None if self._value_obj is self._NO_VALUE_OBJ else self._value_obj

        @staticmethod
        def _render_value(value_obj):
            """Render a deserialized value for output: the same JSON for every browser
            (see utils.render_indexeddb_value)."""
            return utils.render_indexeddb_value(value_obj)

    class FileSystemItem(StorageItem):
        def __init__(self, profile, origin, key, value, seq, state, source_path, last_modified=None,
                     file_exists=None, file_size=None, magic_results=None, file_sha256=None):
            super(WebBrowser.FileSystemItem, self).__init__(
                'file system', profile=profile, origin=origin, key=key, value=value, seq=seq, state=state,
                source_path=source_path, last_modified=last_modified, file_exists=file_exists,
                file_size=file_size, magic_results=magic_results, file_sha256=file_sha256)
            self.profile = profile
            self.origin = origin
            self.key = key
            self.value = value
            self.seq = seq
            self.state = state
            self.source_path = source_path
            self.last_modified = last_modified
            self.file_exists = file_exists
            self.file_size = file_size
            self.magic_results = magic_results
            self.file_sha256 = file_sha256

    class ServiceWorkerUserDataItem(StorageItem):
        def __init__(self, profile, scope_url, registration_id, user_data_key,
                     subsystem, decoded_value, raw_value_size, seq, state, source_path,
                     event_time=None):
            super(WebBrowser.ServiceWorkerUserDataItem, self).__init__(
                'service worker (user data)', profile=profile, origin=scope_url or '',
                key=user_data_key, value=decoded_value, seq=seq, state=state,
                source_path=source_path, interpretation=subsystem,
                last_modified=event_time)
            self.scope_url = scope_url
            self.registration_id = registration_id
            self.user_data_key = user_data_key
            self.subsystem = subsystem
            self.raw_value_size = raw_value_size
            self.event_time = event_time

    class ServiceWorkerCacheStorageItem(StorageItem):
        def __init__(self, profile, storage_key, origin_hash, cache_name, cache_uuid,
                     request_url, request_method, response_status, response_status_text,
                     response_type, response_mime_type, final_url, body_size, body_sha256,
                     entry_time, response_time, source_file, source_path):
            value_parts = []
            if request_method:
                value_parts.append(f'method={request_method}')
            if response_status is not None:
                value_parts.append(f'status={response_status} {response_status_text}'.strip())
            if response_type:
                value_parts.append(f'response_type={response_type}')
            if response_mime_type:
                value_parts.append(f'mime_type={response_mime_type}')
            if body_size is not None:
                value_parts.append(f'body_size={body_size}')
            if body_sha256:
                value_parts.append(f'sha256={body_sha256}')
            if cache_name:
                value_parts.append(f'cache_name={cache_name!r}')
            if final_url:
                value_parts.append(f'final_url={final_url}')
            super(WebBrowser.ServiceWorkerCacheStorageItem, self).__init__(
                'service worker (cache storage)', profile=profile,
                origin=storage_key or origin_hash or '', key=request_url,
                value='; '.join(value_parts), state='Live', source_path=source_path,
                last_modified=entry_time)
            self.storage_key = storage_key
            self.origin_hash = origin_hash
            self.cache_name = cache_name
            self.cache_uuid = cache_uuid
            self.request_url = request_url
            self.request_method = request_method
            self.response_status = response_status
            self.response_status_text = response_status_text
            self.response_type = response_type
            self.response_mime_type = response_mime_type
            self.final_url = final_url
            self.body_size = body_size
            self.body_sha256 = body_sha256
            self.entry_time = entry_time
            self.response_time = response_time
            self.source_file = source_file

    class ServiceWorkerScriptItem(StorageItem):
        def __init__(self, profile, scope_url, version_id, resource_id, url,
                     http_status, content_type, body_size, body_sha256,
                     body_sha256_match, response_time, request_time,
                     source_file, source_path):
            value_parts = [f'resource_id={resource_id}']
            if version_id is not None:
                value_parts.append(f'version_id={version_id}')
            if http_status:
                value_parts.append(f'http_status={http_status}')
            if content_type:
                value_parts.append(f'content_type={content_type}')
            if body_size is not None:
                value_parts.append(f'body_size={body_size}')
            if body_sha256:
                value_parts.append(f'sha256={body_sha256}')
            if body_sha256_match is True:
                value_parts.append('sha256_match=ldb')
            elif body_sha256_match is False:
                value_parts.append('sha256_match=MISMATCH')
            super(WebBrowser.ServiceWorkerScriptItem, self).__init__(
                'service worker (script body)', profile=profile, origin=scope_url or '',
                key=url or f'resource_id={resource_id}', value='; '.join(value_parts),
                state='Live', source_path=source_path, last_modified=response_time)
            self.scope_url = scope_url
            self.version_id = version_id
            self.resource_id = resource_id
            self.url = url
            self.http_status = http_status
            self.content_type = content_type
            self.body_size = body_size
            self.body_sha256 = body_sha256
            self.body_sha256_match = body_sha256_match
            self.response_time = response_time
            self.request_time = request_time
            self.source_file = source_file

    class ServiceWorkerResourceItem(StorageItem):
        def __init__(self, profile, scope_url, version_id, resource_id, url, size_bytes,
                     sha256_checksum, resource_state, seq, state, source_path):
            value_parts = [f'resource_state={resource_state}', f'resource_id={resource_id}']
            if version_id is not None:
                value_parts.append(f'version_id={version_id}')
            if size_bytes is not None:
                value_parts.append(f'size_bytes={size_bytes}')
            if sha256_checksum:
                value_parts.append(f'sha256={sha256_checksum}')
            display_key = url if url else f'resource_id={resource_id}'
            super(WebBrowser.ServiceWorkerResourceItem, self).__init__(
                'service worker (resource)', profile=profile, origin=scope_url or '',
                key=display_key, value='; '.join(value_parts), seq=seq, state=state,
                source_path=source_path)
            self.scope_url = scope_url
            self.version_id = version_id
            self.resource_id = resource_id
            self.url = url
            self.size_bytes = size_bytes
            self.sha256_checksum = sha256_checksum
            self.resource_state = resource_state

    class ServiceWorkerItem(StorageItem):
        def __init__(self, profile, origin, scope_url, script_url, registration_id, version_id,
                     is_active, has_fetch_handler, last_update_check_time, resources_total_size_bytes,
                     navigation_preload_enabled, navigation_preload_header, update_via_cache,
                     script_type, script_response_time, seq, state, source_path):
            value_parts = [f'registration_id={registration_id}', f'version_id={version_id}']
            if is_active is not None:
                value_parts.append(f'is_active={is_active}')
            if has_fetch_handler is not None:
                value_parts.append(f'has_fetch_handler={has_fetch_handler}')
            if resources_total_size_bytes is not None:
                value_parts.append(f'resources_total_size_bytes={resources_total_size_bytes}')
            if navigation_preload_enabled is not None:
                value_parts.append(f'navigation_preload_enabled={navigation_preload_enabled}')
            if navigation_preload_header:
                value_parts.append(f'navigation_preload_header={navigation_preload_header}')
            if update_via_cache is not None:
                value_parts.append(f'update_via_cache={update_via_cache}')
            if script_type is not None:
                value_parts.append(f'script_type={script_type}')
            if script_response_time is not None:
                value_parts.append(f'script_response_time={script_response_time}')
            super(WebBrowser.ServiceWorkerItem, self).__init__(
                'service worker (registration)', profile=profile, origin=origin, key=script_url,
                value='; '.join(value_parts), seq=seq, state=state, source_path=source_path,
                last_modified=last_update_check_time)
            self.scope_url = scope_url
            self.script_url = script_url
            self.registration_id = registration_id
            self.version_id = version_id
            self.is_active = is_active
            self.has_fetch_handler = has_fetch_handler
            self.resources_total_size_bytes = resources_total_size_bytes
            self.navigation_preload_enabled = navigation_preload_enabled
            self.navigation_preload_header = navigation_preload_header
            self.update_via_cache = update_via_cache
            self.script_type = script_type
            self.script_response_time = script_response_time
