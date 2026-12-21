import dataclasses
import datetime
import enum
import functools
import hashlib
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import stat
import struct
import sys
import zoneinfo
from pyhindsight import __version__, chrome_enums

log = logging.getLogger(__name__)

# Seconds between the Windows/Webkit epoch (1601-01-01) and the Unix epoch.
WEBKIT_EPOCH_OFFSET_SECONDS = 11644473600

WEBKIT_EPOCH = datetime.datetime(1601, 1, 1, tzinfo=datetime.UTC)
UNIX_EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.UTC)


# A datetime doesn't record how precise its source was, so a millisecond value and a
# microsecond one that happens to end in 000 look the same. These subclasses carry the
# source's precision in their type, which (unlike an instance attribute) survives
# astimezone(), replace(), arithmetic, copy and pickle. They compare and hash as plain
# datetimes; only formatting reads the precision. A plain datetime means it's unknown.
_TIMESPECS = ('seconds', 'milliseconds', 'microseconds')


class _PreciseDatetime(datetime.datetime):
    timespec = None

    def isoformat(self, sep='T', timespec='auto'):
        if timespec == 'auto':
            timespec = output_timespec(self)
        return super().isoformat(sep, timespec)


class SecondsDatetime(_PreciseDatetime):
    timespec = 'seconds'


class MillisecondsDatetime(_PreciseDatetime):
    timespec = 'milliseconds'


class MicrosecondsDatetime(_PreciseDatetime):
    timespec = 'microseconds'


_PRECISION_CLASSES = {'s': SecondsDatetime, 'ms': MillisecondsDatetime, 'us': MicrosecondsDatetime}


def with_precision(dt, precision):
    """Return dt marked with its source's precision: 's', 'ms' or 'us'."""
    if dt is None or dt in (datetime.datetime.max, datetime.datetime.min):
        return dt
    return _PRECISION_CLASSES[precision](
        dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second, dt.microsecond,
        dt.tzinfo, fold=dt.fold)


def output_timespec(dt):
    """How many fraction digits to write for dt, never dropping any it has.

    A marked datetime gets its source's precision, widened if the value holds finer
    digits than that (arithmetic on it, or a fractional input). An unmarked one gets the
    isoformat() rule: no fraction when the microsecond is 0, otherwise all six digits.
    """
    if dt.microsecond == 0:
        needed = 'seconds'
    elif dt.microsecond % 1000 == 0:
        needed = 'milliseconds'
    else:
        needed = 'microseconds'
    declared = getattr(dt, 'timespec', None)
    if declared is None:
        return 'seconds' if needed == 'seconds' else 'microseconds'
    return max(declared, needed, key=_TIMESPECS.index)

# Above this, a Webkit microsecond value is past datetime.max even after the epoch
# offset is applied, so there is no date to convert it to and it gets clamped.
#
# The bound is deliberately the *Webkit-adjusted* limit rather than the raw
# epoch-microsecond one ((253402300800 + 11644473600) * 1e6, not 253402300800 * 1e6).
# Those two differ by exactly the epoch offset, and values in that gap are unrepresentable
# only if the integer is read as microseconds since 1970 -- read as Webkit microseconds,
# which is what Chrome actually writes and what the conversion below applies, they are
# ordinary (if absurd) dates in the years 9631-9999. Using the lower bound clamped those
# away before the Webkit branch ever saw them.
MAX_CONVERTIBLE_WEBKIT_MICROSECONDS = 265046774400000000


def dict_factory(cursor, row):
    d = {}
    for idx, col in enumerate(cursor.description):
        d[col[0]] = row[idx]
    return d


def text_factory(row_data):
    try:
        return row_data.decode('utf-8')
    except UnicodeDecodeError:
        return row_data


def sha256_file(file_path, chunk_size=1024 * 1024):
    """Return the SHA-256 of a file as hex, or None if it cannot be read.

    Read in chunks so a large file does not have to fit in memory. A hash is
    supplementary to the record it annotates, so an unreadable file returns None
    rather than raising and costing the caller the whole artifact.
    """
    digest = hashlib.sha256()
    try:
        with open(file_path, 'rb') as f:
            for chunk in iter(lambda: f.read(chunk_size), b''):
                digest.update(chunk)
    except OSError as e:
        log.debug(f' - Could not hash {file_path}: {e}')
        return None
    return digest.hexdigest()


def long_path(path):
    """`path` in the form Windows will open past MAX_PATH; unchanged elsewhere.

    Unless long paths are enabled machine-wide (they are off by default), Windows
    refuses any path of 260 characters or more, and a browser profile reaches that
    easily: Service Worker CacheStorage files sit five directories below the profile,
    so evidence kept at an ordinary depth is enough. The extended-length form,
    \\\\?\\C:\\..., is exempt. It has to be absolute and use backslashes, which
    abspath() provides; Windows does no further normalization on it.
    """
    if os.name != 'nt' or not path:
        return path
    path = os.fspath(path)
    if path.startswith('\\\\?\\'):
        return path
    path = os.path.abspath(path)
    if path.startswith('\\\\.\\'):
        # A device path (\\.\C:\..., or \\.\GLOBALROOT\Device\HarddiskVolumeShadowCopy1\...
        # for a shadow copy) only needs its prefix changed. Taken for UNC, it would name a
        # server called ".", and nothing under it would open.
        return '\\\\?\\' + path[4:]
    if path.startswith('\\\\'):
        return '\\\\?\\UNC\\' + path[2:]  # \\server\share\... -> \\?\UNC\server\share\...
    return '\\\\?\\' + path


def short_path(path):
    """The ordinary form of an extended-length path (see long_path); others unchanged.

    Only a drive or UNC path has an ordinary form. One such as \\\\?\\GLOBALROOT\\... or
    \\\\?\\Volume{...}\\... has none, and is left as it is.
    """
    if isinstance(path, str):
        if path.startswith('\\\\?\\UNC\\'):
            return '\\\\' + path[8:]
        drive = path[4:5]
        if (path.startswith('\\\\?\\') and drive.isascii() and drive.isalpha()
                and path[5:6] == ':' and path[6:7] in ('', '\\')):
            return path[4:]
    return path


def normalize_profile_path(path):
    """One spelling for a path Hindsight was pointed at: absolute, normalized, native.

    The profile value on every record is this path, and it used to be the input exactly
    as typed, so D:\\path, D:/path, d:/path/ and a relative path gave four different
    strings for one profile, and a forward-slashed argument came out mixed with the
    backslashes os.path.join adds. abspath() makes it absolute, resolves . and .., drops
    a trailing separator and uses the platform's separator; the drive letter is
    upper-cased, as Windows itself writes it. Letter case elsewhere is left alone,
    because it is how the examiner named the evidence.

    An extended-length or device path (\\\\?\\..., \\\\.\\...) is left as given: it is
    already exact, and abspath() is not meant for it.

    The normalized path must name the directory the input names, since the input is
    what was checked and the normalized path is what is parsed. On Windows, which
    collapses .. lexically itself, abspath() does exactly that. On POSIX a .. after a
    symbolic link goes up from the link's target, so collapsing it lexically could pick
    a different directory (/cases/link/../Default is not /cases/Default when link
    points elsewhere). There, the part up to the last .. is resolved through the
    filesystem, and only the rest, which has no .. left, is normalized lexically; a
    symlink named after the last .. keeps the name it was given.

    That resolution is strict. If part of it does not exist, or is not a directory, the
    path does not resolve for the OS either (/x/missing/../cache and /x/file/../cache
    are not /x/cache), so it is returned absolute but otherwise as given, and every
    later check fails on it as it would have on the input. A non-strict resolution would
    drop the missing part and could name some other directory that does exist.
    """
    if not path:
        return path
    path = os.fspath(path)
    if os.name == 'nt' and path.startswith(('\\\\?\\', '\\\\.\\')):
        return path
    if os.name != 'nt':
        # Only a relative path needs the working directory. Asking for it regardless
        # fails when that directory has been deleted, which would refuse a valid
        # absolute evidence path for a reason that has nothing to do with it.
        if not os.path.isabs(path):
            path = os.path.join(os.getcwd(), path)
        parts = path.split(os.sep)
        if os.pardir in parts:
            last = len(parts) - 1 - parts[::-1].index(os.pardir)
            head = os.sep.join(parts[:last + 1]) or os.sep
            try:
                # The OS resolves the head first: realpath(strict=True) applies .. by
                # dropping the previous name, so it accepts /x/file/.. where the OS
                # refuses to go up from a regular file (ENOTDIR).
                os.stat(head)
                head = os.path.realpath(head, strict=True)
            except OSError:
                return path
            path = os.path.join(head, *parts[last + 1:])
    path = os.path.abspath(path)
    if os.name == 'nt' and path[1:2] == ':':
        path = path[0].upper() + path[1:]
    return path


def relpath(path, start):
    """os.path.relpath() for two paths that may differ in being extended-length.

    Windows treats \\\\?\\C: and C: as different drives, so relpath() raises when only
    one of the two went through long_path(), as when a caller hands a parser its own
    path rather than the browser's.
    """
    return os.path.relpath(long_path(path), long_path(start))


def relpath_inside(path, start):
    """`path` relative to `start` when it is `start` or under it, otherwise None.

    A prefix test is not enough: "abc.default-backup" starts with "abc.default" but is
    beside it, not inside it. Only a first component of exactly ".." means outside, so a
    child named "..hidden" is still inside. Both paths are compared in the same form
    (see relpath), and a path on another Windows drive is outside.
    """
    try:
        rel = relpath(path, start)
    except ValueError:
        return None  # another drive on Windows
    if rel == os.pardir or rel.startswith(os.pardir + os.sep):
        return None
    return rel


def is_link(path):
    """Whether `path` is a symbolic link or a Windows junction.

    os.path.islink() is False for a junction, which leads to another directory all the
    same. A folder that a volume is mounted on is stored like one but isn't a link: it is
    how an image is mounted below an evidence folder.
    """
    if os.path.islink(path):
        return True
    if os.name != 'nt':
        return False
    try:
        tag = os.lstat(path).st_reparse_tag
    except OSError:
        return False
    return tag == stat.IO_REPARSE_TAG_MOUNT_POINT and not os.path.ismount(path)


def _leads_outside(link, roots):
    """Where `link` leads, when that is outside every one of `roots`; otherwise None.

    '' when that can't be worked out, so that such a link isn't read through either.
    """
    try:
        target = os.path.realpath(link)
    except (OSError, RecursionError):  # up to Python 3.12, a very long chain of links recurses
        return ''
    # The root as given counts too: for a link it can't resolve, such as one to itself,
    # Windows leaves a short name (RUNNER~1) that realpath() spells out in the root.
    if any(relpath_inside(target, base) is not None
           for root in roots for base in (os.path.realpath(root), long_path(root))):
        return None
    return target


def outside_link(path, roots):
    """(link, target) for the first link on the way to `path` that leaves `roots`, or None.

    A link in an extracted image keeps the target it had on its own computer, such as
    /home/user/.cache, and here that names a file on the examiner's computer. Only what
    is below a root is checked: a root is what the examiner chose to parse, so it may
    itself be a link, or be reached through one. A path in no root is checked below the
    folder it shares with them, and one that shares none is held to its own folder: a
    link above that is this computer's, as /var is on macOS.
    """
    path = long_path(path)
    containing = []
    shared = []
    for root in roots:
        root = long_path(root)
        try:
            common = os.path.commonpath([path, root])
        except ValueError:
            continue  # another drive on Windows
        if len(common) >= len(root.rstrip(os.sep)):
            containing.append(common)
        elif common != os.path.dirname(common):  # more than the top of the disk
            shared.append(common)
    # A folder above a root isn't itself allowed: --cache can name one below a link, whose
    # other files stay off limits. So a root that holds the path decides, and failing that
    # the highest shared folder, which leaves the most to check.
    if containing:
        current = max(containing, key=len)
    elif shared:
        current = min(shared, key=len)
    else:
        current = os.path.dirname(path)
    for name in path[len(current):].split(os.sep):
        if not name:
            continue
        current = os.path.join(current, name)
        if is_link(current):
            target = _leads_outside(current, roots)
            if target is not None:
                return current, target
    return None


def outside_links(path, roots, unreadable=None):
    """[(link, target)] for links leaving `roots`, on the way to `path` or anywhere in it.

    Links that stay inside `roots` are followed, as reading the directory would. A directory
    that can't be listed is added to the list `unreadable`, as (directory, error).
    """
    found = outside_link(path, roots)
    if found:
        return [found]
    links = []
    seen = set()
    pending = [path]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                entries = list(entries)
        except (FileNotFoundError, NotADirectoryError):
            continue  # missing, or a file
        except OSError as e:
            if unreadable is not None:
                unreadable.append((directory, e))
            continue
        for entry in entries:
            # The listing already says which entries are links of some kind, so a cache of
            # many thousand files isn't opened one file at a time to find out.
            linked = entry.is_symlink() or (
                os.name == 'nt' and entry.stat(follow_symlinks=False).st_reparse_tag and is_link(entry.path))
            if linked:
                target = _leads_outside(entry.path, roots)
                if target is not None:
                    links.append((entry.path, target))
                    continue
                inside = os.path.realpath(entry.path)
                if inside in seen:
                    continue
                seen.add(inside)
            # Not entry.is_dir(), which raises for a link that leads back to itself.
            if os.path.isdir(entry.path) if linked else entry.is_dir(follow_symlinks=False):
                pending.append(entry.path)
    return links


def describe_outside_link(link, target):
    if not target:
        return f'{short_path(link)} is a link that could not be followed to its end, so it was not read'
    return (f'{short_path(link)} is a link to {short_path(target)}, outside the input '
            f'folder, so it was not read')


def note_open_failure(browser, database_path, database_name, reason):
    """Remember why a database could not be opened, for the caller to report.

    The parser that asked for the database usually turns a failure into `return None`,
    which reaches the driver as "this artifact could not be read" -- true, but with the
    reason left behind in an unrelated log line. Stashing it here lets the artifact's own
    summary line name the file and the reason, so the log can be read top-down.
    """
    try:
        browser.last_open_failure = (
            short_path(os.path.join(database_path, database_name)), str(reason))
    except AttributeError:
        pass


# The main file plus everything SQLite reads alongside it. Without the -wal, committed
# transactions not yet checkpointed are missing; without a hot -journal, a half-written
# transaction is read as if it had committed.
SQLITE_SIDECAR_SUFFIXES = ('', '-wal', '-shm', '-journal')


def open_sqlite_db(chrome, database_path, database_name):
    log.info(f' - Reading from {database_name} in {database_path}')

    roots = getattr(chrome, 'evidence_roots', None) or [database_path]
    for suffix in SQLITE_SIDECAR_SUFFIXES:
        # A sidecar counts too: without it the database reads as older or damaged.
        found = outside_link(os.path.join(database_path, database_name + suffix), roots)
        if found:
            reason = describe_outside_link(*found)
            log.error(f' - Not opening {database_name}: {reason}')
            note_open_failure(chrome, database_path, database_name, reason)
            return None

    if not os.path.exists(os.path.join(database_path, database_name)):
        log.info(f'   - Failed; {database_name} does not exist in {database_path}')
        note_open_failure(chrome, database_path, database_name, 'file does not exist')
        return False

    # Always work on a copy, even under no_copy. Opening a database in place changes it:
    # closing the last connection checkpoints the WAL into the main file and deletes the
    # -wal and -shm (and with them any frames left from earlier WAL generations), and a
    # hot -journal is rolled back into the main file. mode=ro is no way around this, as it
    # still writes the -shm and cannot open a database with a hot journal at all; and
    # immutable=1 ignores the WAL, so committed rows that only it holds go unseen.
    try:
        db_path_to_open = os.path.join(chrome.copy_dir(), database_name)
        for suffix in SQLITE_SIDECAR_SUFFIXES:
            src = os.path.join(database_path, database_name + suffix)
            # The main file is copied without a check, so if it is gone by now the copy
            # fails; skipped, sqlite3.connect would create an empty database in its place.
            if not suffix or os.path.exists(src):
                shutil.copyfile(src, db_path_to_open + suffix)
            elif os.path.exists(db_path_to_open + suffix):
                # Left by an earlier copy of a same-named database (Firefox has one
                # data.sqlite per origin); SQLite would apply it to this one.
                os.remove(db_path_to_open + suffix)
    except Exception as e:
        log.error(f' - Error copying {database_name}: {e}')
        note_open_failure(chrome, database_path, database_name, f'could not be copied ({e})')
        return None

    db_conn = None
    try:
        db_conn = sqlite3.connect(db_path_to_open)

        # Use a dictionary cursor
        db_conn.row_factory = dict_factory
        db_conn.text_factory = text_factory

        # Execute a test query to make sure the database is not corrupted
        db_conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")

    except Exception as e:
        log.error(f' - Error opening {database_name}: {e}')
        note_open_failure(chrome, database_path, database_name, str(e))
        if db_conn is not None:
            db_conn.close()
        return None

    return db_conn


def stage_file(browser, file_path):
    """Return a path to read *file_path* from, copying it to temp_dir unless no_copy is set.

    Unlike SQLite databases (which must always be copied to avoid WAL/journal side effects),
    plain JSON/binary/lz4 files can be read directly when ``--no_copy`` is requested.
    A short path hash prefix prevents collisions when distinct files share the same basename.
    """
    if getattr(browser, 'no_copy', False):
        return file_path

    digest = hashlib.sha256(
        os.path.abspath(file_path).encode('utf-8', 'surrogateescape')
    ).hexdigest()[:16]
    stem, ext = os.path.splitext(os.path.basename(file_path))
    if len(ext.encode('utf-8', 'surrogateescape')) > 16:
        ext = ''
    # Keep the staged filename well below common 255-byte filesystem component limits.
    prefix = f'{digest}_'
    max_stem_bytes = 120 - len(prefix) - len(ext.encode('utf-8', 'surrogateescape'))
    stem_bytes = stem.encode('utf-8', 'surrogateescape')[:max(0, max_stem_bytes)]
    safe_stem = stem_bytes.decode('utf-8', 'ignore').rstrip(' .')
    dst_name = f'{prefix}{safe_stem}{ext}' if safe_stem else f'{digest}{ext}'
    dst = os.path.join(browser.copy_dir(), dst_name)
    try:
        shutil.copyfile(file_path, dst)
    except Exception:
        if os.path.exists(dst):
            try:
                os.remove(dst)
            except OSError:
                pass
        raise
    return dst


def format_plugin_output(name, version, items):
    width = 80
    left_side = width * 0.55
    full_plugin_name = "{} (v{})".format(name, version)
    pretty_name = f"{full_plugin_name:>{int(left_side)}}:{' '.join(['-', items, '-']):^{(width - int(left_side) - 2)}}"
    return pretty_name


def format_meta_output(name, content):
    left_side = 17
    pretty_name = "{name:>{left_width}}: {content}" \
        .format(name=name, left_width=int(left_side), content=content)
    return pretty_name


def format_http_headers(pairs):
    """HTTP headers as JSON text: {"name": ["value", ...], ...}, or '' for none.

    Every cache parser writes its headers through this, so the column parses the same
    way whichever browser or cache it came from (#337). It used to be a Python dict's
    repr, which nothing could parse, and a dict holds one value per name: a header sent
    twice (Vary, Accept-CH, Content-Security-Policy) kept only one of its values. Each
    name keeps every value here, in the order given; names are kept as given.

    `pairs` is None when the headers were not recovered, which renders '', and an
    empty iterable when the response carried none, which renders '{}'.
    """
    if pairs is None:
        return ''
    headers = {}
    for name, value in pairs:
        headers.setdefault(str(name), []).append('' if value is None else str(value))
    return json.dumps(headers, ensure_ascii=False)


class ObjectMapKey(object):
    """A JS Map key a Python dict would mishandle as a plain key.

    A Map holds an object key by identity, so two that look alike (two {} or two equal
    Dates) are two entries, and Python can't use a dict or list as a key at all. Some
    primitives would merge in Python though they are distinct in a Map: true with 1,
    the BigInt 1n with the number 1. This wrapper hashes and compares by identity, so a
    reader keeps every entry, and render_indexeddb_value writes the value it wraps.
    """
    __slots__ = ('value',)

    def __init__(self, value):
        self.value = value

    def __repr__(self):
        return f'ObjectMapKey({self.value!r})'


def render_indexeddb_value(value):
    """Render a deserialized IndexedDB value as one line of strict JSON.

    Chrome and Firefox both render through this, so an IndexedDB Value is parseable
    whichever browser it came from (#328). Chrome used to write Python's repr and Firefox
    JSON cut at 2,000 characters. Nothing is truncated here: SQLite and JSONL keep the
    whole value, and the XLSX writer already cuts cells at Excel's limit and marks the cut.

    JSON has no form for some values the readers return. Each one gets a defined one
    instead of Python's text inside the JSON:

    - bytes: lowercase hex, as key_raw already is.
    - set: a list, sorted so the same value always renders the same.
    - datetime: ISO 8601. A plain datetime here is a JavaScript Date, which holds
      milliseconds, so it gets exactly three fraction digits; isoformat() alone would
      write six, or none for a whole second.
    - NaN and the infinities: the strings "NaN", "Infinity" and "-Infinity", their
      JavaScript names, since strict JSON has no number for them.
    - enum members: their name.
    - dataclasses (a CryptoKey, a blob reference): an object of their fields.
    - a regular expression: "/pattern/".
    - an object that contains itself: "<circular reference>" where it repeats. V8 and
      Firefox's structured clone both keep back-references, so a value can be cyclic.
    - a map whose keys collide once made strings (a JS Map holding both 1 and "1"):
      {"<map entries>": [[key, value], ...]}, each key keeping its own JSON type, since
      an object would keep only one of the colliding entries.
    - an ObjectMapKey (a Map key held by identity): the value it wraps. As a key its
      name is that value's JSON text; two that render alike collide as above.
    - an integer too long for Python to write in decimal (a BigInt past
      sys.get_int_max_str_digits(), 4,300 digits by default): its hex text as a JSON
      string, such as "0x1f...". Hex has no such limit.
    - anything else, JavaScript's undefined among them: its str() as a JSON string.

    A value nested too deeply for Python's recursion limit renders as the JSON string
    "<too deeply nested to render>". Raising instead would abort the whole SQLite or
    JSONL export, not just this record. The old repr hit the same limit.
    """
    try:
        return json.dumps(_jsonable(value, set()), ensure_ascii=False, allow_nan=False)
    except RecursionError:
        log.warning(' - An IndexedDB value was too deeply nested to render')
        return json.dumps('<too deeply nested to render>')


def _jsonable(value, active):
    """A copy of value made of JSON types only. `active` holds the ids of the containers
    being rendered on the current path, to catch cycles; a container referenced twice
    without a cycle renders in full both times.

    The containers use loops, not comprehensions: before Python 3.12 each comprehension
    is a frame of its own, which would halve the nesting depth this can render."""
    # Before the str check: a str-backed enum member is a str too, and renders by name.
    if isinstance(value, enum.Enum):
        return value.name if value.name is not None else _jsonable(value.value, active)
    if isinstance(value, ObjectMapKey):
        return _jsonable(value.value, active)
    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, int):
        value = int(value)
        # Python refuses to write an int longer than sys.get_int_max_str_digits()
        # decimal digits (4,300 by default), and json.dumps would raise ValueError at
        # export time, aborting the whole SQLite or JSONL output. A JS BigInt can be
        # that long. Below about 3 bits a digit it can't be, so only long ones are tried.
        limit = sys.get_int_max_str_digits()
        if limit and value.bit_length() > limit * 3:
            try:
                str(value)
            except ValueError:
                return hex(value)
        return value
    if isinstance(value, float):
        if math.isnan(value):
            return 'NaN'
        if math.isinf(value):
            return 'Infinity' if value > 0 else '-Infinity'
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    if isinstance(value, datetime.datetime) and not isinstance(value, _PreciseDatetime):
        # Both readers return a JS Date as a plain datetime; Dates are milliseconds.
        # Not with_precision(): it leaves datetime.min unmarked, and a Date can be that.
        timespec = 'milliseconds' if value.microsecond % 1000 == 0 else 'microseconds'
        return value.isoformat(timespec=timespec)
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, re.Pattern):
        return f'/{value.pattern}/'

    if isinstance(value, (dict, list, tuple, set, frozenset)) or (
            dataclasses.is_dataclass(value) and not isinstance(value, type)):
        if id(value) in active:
            return '<circular reference>'
        active.add(id(value))
        try:
            if isinstance(value, dict):
                # Keys become strings: a str key is kept, any other becomes the JSON
                # text of its rendering, so the number 1 becomes "1". If two keys come
                # out the same that way, an object would keep only one of them, so the
                # map is written as typed [key, value] pairs instead.
                entries = []
                names = set()
                collided = False
                for key, item in value.items():
                    rendered_key = _jsonable(key, active)
                    name = rendered_key if isinstance(rendered_key, str) else json.dumps(
                        rendered_key, ensure_ascii=False)
                    collided = collided or name in names
                    names.add(name)
                    entries.append((rendered_key, name, _jsonable(item, active)))
                if collided:
                    pairs = []
                    for rendered_key, _, item in entries:
                        pairs.append([rendered_key, item])
                    return {'<map entries>': pairs}
                result = {}
                for _, name, item in entries:
                    result[name] = item
                return result
            if isinstance(value, (list, tuple, set, frozenset)):
                items = []
                for item in value:
                    items.append(_jsonable(item, active))
                if isinstance(value, (set, frozenset)):
                    items.sort(key=lambda v: json.dumps(v, ensure_ascii=False))
                return items
            fields = {}
            for field in dataclasses.fields(value):
                fields[field.name] = _jsonable(getattr(value, field.name), active)
            return fields
        finally:
            active.discard(id(value))

    return str(value)


def indexeddb_value_contains(value, word):
    """Whether render_indexeddb_value(value) would contain word, without rendering it.

    Rendering is the slow part of searching an IndexedDB value, and few values hold any
    one word. `word` must be letters only, so that JSON never escapes it, and more than
    hex digits, so that bytes never spell it.
    """
    seen = set()
    stack = [value]
    while stack:
        value = stack.pop()
        # Nearly every value is one of these exact types, and this is the check's inner loop.
        kind = type(value)
        if kind is str:
            if word in value:
                return True
        elif kind is int or kind is float or kind is bool or value is None:
            continue
        elif kind is dict or kind is list:
            if value and id(value) not in seen:
                seen.add(id(value))
                stack.extend(value)
                if kind is dict:
                    stack.extend(value.values())
        # The rest, in the order _jsonable checks them.
        elif isinstance(value, enum.Enum):
            stack.append(value.name if value.name is not None else value.value)
        elif isinstance(value, str):
            if word in value:
                return True
        elif isinstance(value, (int, float, bytes, bytearray, memoryview, datetime.date, datetime.time)):
            continue
        elif isinstance(value, ObjectMapKey):
            stack.append(value.value)
        elif isinstance(value, (dict, list, tuple, set, frozenset)) or (
                dataclasses.is_dataclass(value) and not isinstance(value, type)):
            if id(value) in seen:
                continue
            seen.add(id(value))
            if isinstance(value, dict):
                stack.extend(value.keys())
                stack.extend(value.values())
            elif dataclasses.is_dataclass(value):
                for field in dataclasses.fields(value):
                    stack.append(field.name)
                    stack.append(getattr(value, field.name))
            else:
                stack.extend(value)
        else:
            stack.append(str(value.pattern) if isinstance(value, re.Pattern) else str(value))
    return False


class MyEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, datetime.datetime):
            return obj.isoformat()
        elif isinstance(obj, bytes):
            return str(obj, encoding='utf-8', errors='replace')
        else:
            return obj.__dict__


# The units to_datetime can be told a number is in: epoch, timedelta argument, precision.
_TIMESTAMP_UNITS = {
    'webkit_us': (WEBKIT_EPOCH, 'microseconds', 'us'),
    'unix_us': (UNIX_EPOCH, 'microseconds', 'us'),
    'unix_ms': (UNIX_EPOCH, 'milliseconds', 'ms'),
    'unix_s': (UNIX_EPOCH, 'seconds', 's'),
}


def to_datetime(timestamp, timezone=None, quiet=False, none_if_unset=False,
                none_on_failure=False, unit=None):
    """Convert a variety of timestamp formats to a datetime object.

    A value ends up one of three ways:

    - It converts, and the datetime is returned.
    - It is too far in the future: past what a datetime can hold (the end of year 9999),
      in UTC or once moved to `timezone`. Cookies set to never expire are the usual
      case. The latest time that fits is returned in its place, so that it still reads
      and sorts as the far future.
    - It can't be read as a time at all, and the 1970 epoch is returned.

    A datetime with no timezone is taken as UTC.

    Pass `unit` ('webkit_us', 'unix_us', 'unix_ms' or 'unix_s') when the source's format
    says what the number is. Without it the unit is guessed from the number's size, which
    only works for some ranges of dates: Unix microseconds and milliseconds, for example,
    are recognized from mid-2010 to early 2049 and are unreadable outside that. With a unit,
    None (the source has no value) returns None, rather than the 1970 stand-in.

    Each flag changes one thing:

    - none_on_failure returns None in place of both stand-ins (year 9999 and 1970), since
      either can pass for a time the browser recorded. Callers that opt in should keep
      the raw value themselves: None says only that no time could be read, not what was
      actually stored.
    - quiet skips the log warning. It never changes what is returned.
    - none_if_unset returns None for the common Chrome "unset" sentinels, 0 and the
      all-ones value (0xffffffffffffffff / UINT64_MAX). Off by default to preserve
      existing behavior (callers and the Timeline rely on 0 -> epoch).

    For a field known to hold a time, the defaults suit: a bad value gets a stand-in and
    a warning. To ask whether some value might be a time, pass quiet=True and
    none_on_failure=True and skip it on None; the stand-ins would turn any large number
    into a year 9999 event.
    """
    original = timestamp
    if unit is not None and unit not in _TIMESTAMP_UNITS:
        raise ValueError(f'unknown timestamp unit {unit!r}')
    if unit is not None and timestamp is None:
        return None

    def unreadable(reason):
        if not quiet:
            log.warning(f'Exception parsing {original!r} to datetime: {reason}')
        return None if none_on_failure else UNIX_EPOCH

    def too_far_in_future():
        if none_on_failure:
            stand_in = None
        else:
            stand_in = datetime.datetime.max.replace(tzinfo=datetime.UTC)
            if timezone is not None:
                try:
                    stand_in = stand_in.astimezone(timezone)
                except OverflowError:
                    # Ahead of UTC, local time reaches the end of year 9999 first.
                    stand_in = datetime.datetime.max.replace(tzinfo=timezone)
        if not quiet:
            outcome = 'not used as a time' if stand_in is None else f'replaced with {stand_in}'
            log.warning(f'Timestamp value {original!r} is too large to convert; {outcome}')
        return stand_in

    def in_timezone(converted):
        if timezone is None:
            return converted
        try:
            return converted.astimezone(timezone)
        except OverflowError as e:
            # Only a time within a day of either end of datetime's range gets here.
            if converted.year == datetime.MAXYEAR:
                return too_far_in_future()
            return unreadable(e)

    try:
        if none_if_unset:
            if timestamp is None:
                return None
            try:
                if int(timestamp) in (0, 0xffffffffffffffff):
                    return None
            except (TypeError, ValueError, OverflowError):
                pass  # not an integer-like value (e.g. a datetime or unparseable string)

        if isinstance(timestamp, datetime.datetime):
            # The vendored readers return UTC times with no timezone set. astimezone()
            # would take one as local time on the machine running Hindsight.
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=datetime.UTC)
            return in_timezone(timestamp)

        # Keep an integer as an integer. A WebKit microsecond value of today's size has
        # more digits than a double holds (float(13363303391354559) is ...560), and
        # dividing down to float seconds loses more, so a float conversion lands a
        # microsecond or two off the stored value. A float input (some Preferences values
        # are fractional seconds) has no more precision to keep and is used as-is.
        value = None
        if isinstance(timestamp, (int, str, bytes)):
            try:
                value = int(timestamp)
            except ValueError:
                pass  # e.g. '1.5'; falls back to the float below
        if value is None:
            value = float(timestamp)

        if unit is not None:
            epoch, step, precision = _TIMESTAMP_UNITS[unit]
            try:
                converted = with_precision(epoch + datetime.timedelta(**{step: value}), precision)
            except OverflowError:
                if value > 0:
                    return too_far_in_future()
                return unreadable('before year 1')
            return in_timezone(converted)

        # The units below are added to their epoch as a timedelta, which takes an int
        # exactly (and rounds a float to the nearest microsecond), rather than divided
        # down to float seconds first.

        # Each branch marks the result with its unit's precision (see with_precision).

        # Very big Webkit microseconds (18 digits), most often cookie expiry dates.
        if value >= MAX_CONVERTIBLE_WEBKIT_MICROSECONDS:
            return too_far_in_future()

        # Webkit microseconds (17 digits)
        elif value > 12000000000000000:  # ts > 1981
            converted = with_precision(
                WEBKIT_EPOCH + datetime.timedelta(microseconds=value), 'us')

        # Epoch microseconds (16 digits)
        elif 2500000000000000 > value > 1280000000000000:  # 2049 > ts > 2010
            converted = with_precision(
                UNIX_EPOCH + datetime.timedelta(microseconds=value), 'us')

        # Epoch milliseconds (13 digits)
        elif 2500000000000 > value > 1280000000000:  # 2049 > ts > 2010
            converted = with_precision(
                UNIX_EPOCH + datetime.timedelta(milliseconds=value), 'ms')

        # Webkit milliseconds (14 digits)
        elif 15000000000000 > value > 12906777600000:  # 2076 > ts > 2009
            converted = with_precision(
                WEBKIT_EPOCH + datetime.timedelta(milliseconds=value), 'ms')

        # Webkit seconds (11 digits)
        elif 15000000000 > value >= 12900000000:  # 2076 > ts > 2009
            converted = with_precision(
                WEBKIT_EPOCH + datetime.timedelta(seconds=value), 's')

        # Epoch seconds (10 digits typically, but could be less). A number that fits none
        # of the units above lands here too, and is unreadable if it is past year 9999 as
        # seconds. Not fromtimestamp(): its range depends on the OS, and on Windows it
        # fails past about year 3000.
        else:
            converted = with_precision(
                UNIX_EPOCH + datetime.timedelta(seconds=value), 's')

        return in_timezone(converted)
    except OverflowError:
        return unreadable('out of range for every unit it could be in')
    except Exception as e:
        return unreadable(e)


def decode_page_transition(raw, versions=None):
    """Decode a Chrome page transition integer into a human-readable string.

    Args:
        raw: Integer transition value (core type in lower 8 bits, qualifiers in upper bits).
        versions: The profile's possible Chrome versions. Core type 6 meant START_PAGE
            before Chrome 23 and AUTO_TOPLEVEL after; when the versions don't settle which,
            or aren't given, the label gives both meanings with the number.

    Returns:
        String like 'typed; From Address Bar; ' or None if raw is None. A core type or
        qualifier bits Hindsight doesn't know are written with their number, since the
        output keeps only this string.
    """
    if raw is None:
        return None

    # If the transition has already been translated to a string, just use that
    if isinstance(raw, str):
        return raw

    core_mask = 0xff
    qualifier_mask = 0xFFFFFF00
    code = raw & core_mask

    if code in chrome_enums.PAGE_TRANSITION_CORE_BEFORE_23:
        old_label = chrome_enums.PAGE_TRANSITION_CORE_BEFORE_23[code]
        new_label = chrome_enums.PAGE_TRANSITION_CORE[code]
        changed = chrome_enums.PAGE_TRANSITION_CORE_CHANGED_VERSION
        if versions and max(versions) < changed:
            result = old_label + '; '
        elif versions and min(versions) >= changed:
            result = new_label + '; '
        else:
            result = (f'[Ambiguous {code}: {old_label} (Chrome {changed - 1} and earlier) or '
                      f'{new_label} (Chrome {changed}+)]; ')
    elif code in chrome_enums.PAGE_TRANSITION_CORE:
        result = chrome_enums.PAGE_TRANSITION_CORE[code] + '; '
    else:
        result = f'[Error - Unknown Transition: {code}]; '

    known_bits = 0
    for qualifier in chrome_enums.PAGE_TRANSITION_QUALIFIER:
        known_bits |= qualifier
        if raw & qualifier == qualifier:
            result += chrome_enums.PAGE_TRANSITION_QUALIFIER[qualifier] + '; '

    # Older Chrome versions store the column as a signed 32-bit integer, so a value with the
    # top bit set reads as negative. Masking with qualifier_mask gives the unsigned bits.
    unknown_bits = raw & qualifier_mask & ~known_bits
    if unknown_bits:
        result += f'[Error - Unknown Qualifier Bits: {unknown_bits:#010x}]; '

    return result


@functools.lru_cache(maxsize=None)
def _zone_names():
    """Map each IANA zone name, lowercased, to its proper spelling."""
    return {name.lower(): name for name in zoneinfo.available_timezones()}


def parse_timezone(value):
    """Return the tzinfo a timezone setting names, or None if it names none.

    Accepts an IANA name ("Asia/Kolkata", "America/New_York", "UTC") or a fixed offset
    from UTC ("UTC+5:30", "UTC+05:30", "+0530", "GMT-3"). IANA has fixed-offset zones
    only for whole hours (Etc/GMT-5, and nothing for +5:30), so without the second form
    the only way to ask for a half- or quarter-hour offset was to know a city in it.

    The sign means what it says: "GMT-3" is three hours behind UTC. IANA's Etc zones
    invert it ("Etc/GMT-3" is three hours ahead), and that form still goes to zoneinfo
    and keeps its IANA meaning.
    """
    if isinstance(value, datetime.tzinfo):
        return value
    if not isinstance(value, str) or not value.strip():
        return None

    match = re.fullmatch(r'(?:UTC|GMT)?([+-])(\d{1,2})(?::?(\d{2}))?',
                         value.replace(' ', ''), re.IGNORECASE)
    if match:
        sign, hours, minutes = match.groups()
        offset = datetime.timedelta(hours=int(hours), minutes=int(minutes or 0))
        # Offsets in use run from -12:00 to +14:00. Accept up to 14 hours either way;
        # anything past that is a typo.
        if int(minutes or 0) > 59 or offset > datetime.timedelta(hours=14):
            return None
        return datetime.timezone(-offset if sign == '-' else offset)

    # Names are matched without regard to case. Otherwise "asia/kolkata" works only on a
    # case-insensitive filesystem, and when it does the header says "asia/kolkata".
    name = value.strip()
    name = _zone_names().get(name.lower(), name)
    try:
        return zoneinfo.ZoneInfo(name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError):
        # OSError: on Windows, a name with a character no path can hold (a tab, say)
        # fails in the file lookup rather than as "not found".
        return None


def friendly_date(timestamp):
    """Format a time for XLSX and SQLite with as many fraction digits as its source has.

    See output_timespec. The offset is left off; the report's timezone covers it.
    """
    if isinstance(timestamp, (str, int)):
        timestamp = to_datetime(timestamp)
    elif timestamp is None:
        return ''
    timespec = output_timespec(timestamp)
    text = timestamp.strftime('%Y-%m-%d %H:%M:%S')
    if timespec == 'milliseconds':
        text += f'.{timestamp.microsecond // 1000:03d}'
    elif timespec == 'microseconds':
        text += f'.{timestamp.microsecond:06d}'
    return text


def describe_exception(e):
    """Name an exception for a failure reason: 'TypeName: message', or 'TypeName'.

    `str(e)` alone is blank for a bare `raise ValueError()`, which ccl does, and which
    would leave a reason reading 'unexpected exception ()'.
    """
    message = str(e)
    return f'{type(e).__name__}: {message}' if message else type(e).__name__


def iterate_leveldb_records(ldb_records, unparsed):
    """Yield the raw records of a RawLevelDb, one file at a time, reporting damage.

    ccl_leveldb skips damage in a .log file and reads on, as LevelDB does, and skips
    an unreadable data block in a table (.ldb) file and reads the next one, listing
    each skip in the file's `damage`; a file with any is reported as an unparsed
    source after its readable records are yielded. Zero-filled space, which Chrome
    leaves at the end of a .log file after an abrupt shutdown, holds no records and
    is not damage. A table file whose index or footer is damaged can still raise, and
    raised from RawLevelDb.iterate_records_raw() that would end the run; instead the
    records read before it are kept, the file is reported, and the remaining files
    are read.
    """
    # Same order as RawLevelDb.iterate_records_raw(), which offers no per-file hook.
    for ldb_file in sorted(ldb_records._files, key=lambda f: f.file_no):
        try:
            yield from ldb_file
        except (ValueError, IndexError, struct.error) as e:
            unparsed.source(ldb_file.path, f'damaged LevelDB data ({describe_exception(e)})')
            continue
        except OSError as e:
            # ccl opens each file by name when it is read, not when the LevelDB is opened,
            # so a file removed in between (Chrome compacting a live profile read with
            # --no-copy) fails here. Report it and read the other files.
            unparsed.source(ldb_file.path, f'LevelDB file could not be read ({describe_exception(e)})')
            continue
        damage = getattr(ldb_file, 'damage', None)
        if damage:
            skipped = sum(d.length for d in damage)
            unparsed.source(ldb_file.path, f'damaged LevelDB data ({skipped} bytes skipped in '
                                           f'{len(damage)} place{"s" if len(damage) > 1 else ""}; '
                                           f'first at offset {damage[0].offset}: {damage[0].reason})')


def get_ldb_records(ldb_path, unparsed, prefix=''):
    """Open a LevelDB at given path and return a list of records, optionally
    filtered by a prefix string. Key and value are kept as byte strings.

    A LevelDB that cannot be opened, and a file in it that is damaged, is reported to
    `unparsed` (a ParseFailures), so the artifact shows as partial rather than as a
    clean read of fewer records."""

    try:
        from pyhindsight.lib.ccl_chromium_reader.storage_formats import ccl_leveldb
    except ImportError:
        log.warning(f' - Failed to import ccl_leveldb; unable to process {ldb_path}')
        return []

    # The ldb key and value are both bytearrays, so the prefix must be too. We allow
    # passing the prefix into this function as a string for convenience.
    if isinstance(prefix, str):
        prefix = prefix.encode()

    try:
        db = ccl_leveldb.RawLevelDb(ldb_path)
    except Exception as e:
        unparsed.source(ldb_path, f'could not open as LevelDB ({e})')
        return []

    cleaned_records = []

    try:
        for record in iterate_leveldb_records(db, unparsed):
            cleaned_record = record.__dict__

            if record.file_type.name == 'Ldb':
                cleaned_record['key'] = record.key[:-8]

            if cleaned_record['key'].startswith(prefix):
                cleaned_record['key'] = cleaned_record['key'][len(prefix):]
                cleaned_record['state'] = cleaned_record['state'].name
                cleaned_record['file_type'] = cleaned_record['file_type'].name

                cleaned_records.append(cleaned_record)

    except Exception as e:
        unparsed.source(ldb_path, f'error reading LevelDB ({describe_exception(e)})')

    db.close()
    return cleaned_records


def schemaless_proto(data):
    """Parse bytes as a protobuf message without a schema, or return None if they are not one.

    Every field lands in the message's unknown fields. The bytes only count as a message if
    they hold at least one field and re-serialize to exactly the same bytes, so nothing is lost
    when they are written out with proto_to_text."""
    from google.protobuf import empty_pb2, unknown_fields

    try:
        message = empty_pb2.Empty.FromString(data)
    except Exception:
        return None
    if not len(unknown_fields.UnknownFieldSet(message)) or message.SerializeToString() != data:
        return None
    return message


def is_printable_text(data):
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        return False
    return all(c.isprintable() or c in '\t\n\r' for c in text)


# How many levels of nested values proto_to_text decodes; the same limit protobuf applies when
# parsing. Each level is a Python and a native stack frame, and on Python 3.11 a few thousand of
# them overflow the native stack (a crash no except clause can catch) before RecursionError is
# raised. Past this depth a value is written as escaped bytes, so nothing is lost.
MAX_PROTO_NESTING = 100


def _unknown_fields_to_lines(fields, indent, depth=0):
    from google.protobuf.internal import wire_format
    from google.protobuf import text_encoding

    pad = ' ' * indent
    lines = []
    for field in fields:
        name = field.field_number
        if field.wire_type == wire_format.WIRETYPE_START_GROUP:
            lines.append(f'{pad}{name} {{')
            lines.extend(_unknown_fields_to_lines(field.data, indent + 2, depth + 1))
            lines.append(f'{pad}}}')
        elif field.wire_type != wire_format.WIRETYPE_LENGTH_DELIMITED:
            lines.append(f'{pad}{name}: {field.data}')
        elif is_printable_text(field.data):
            lines.append(f'{pad}{name}: "{text_encoding.CEscape(field.data, as_utf8=True)}"')
        elif depth < MAX_PROTO_NESTING and (nested := schemaless_proto(field.data)) is not None:
            lines.append(f'{pad}{name} {{')
            lines.extend(_message_to_lines(nested, indent + 2, depth + 1))
            lines.append(f'{pad}}}')
        else:
            lines.append(f'{pad}{name}: "{text_encoding.CEscape(field.data, as_utf8=False)}"')
    return lines


def _message_to_lines(message, indent, depth=0):
    import io
    from google.protobuf import message_factory, text_format, unknown_fields

    pad = ' ' * indent
    lines = []
    for field, value in message.ListFields():
        if field.message_type is not None and field.message_type.GetOptions().map_entry:
            # A map arrives as a dict; write it the way text format does, one entry per key.
            entry_class = message_factory.GetMessageClass(field.message_type)
            values = []
            for k in sorted(value):
                entry = entry_class(key=k)
                if field.message_type.fields_by_name['value'].message_type is not None:
                    entry.value.CopyFrom(value[k])
                else:
                    entry.value = value[k]
                values.append(entry)
        else:
            values = value if field.is_repeated else [value]
        for v in values:
            if field.message_type is not None:
                lines.append(f'{pad}{field.name} {{')
                lines.extend(_message_to_lines(v, indent + 2, depth + 1))
                lines.append(f'{pad}}}')
            else:
                out = io.StringIO()
                text_format.PrintField(field, v, out, indent=indent, as_utf8=True)
                lines.append(out.getvalue().rstrip('\n'))
    lines.extend(_unknown_fields_to_lines(unknown_fields.UnknownFieldSet(message), indent, depth))
    return lines


def proto_to_text(message):
    """Write a decoded protobuf message in text format, including the fields its .proto does
    not define (removed since, added later, or specific to one browser), which appear by number.

    protobuf's own print_unknown_fields option is not used because it reads some short strings
    (such as "t") as an empty nested message and drops them. Here an unknown value is shown as
    text if it is printable UTF-8, as a nested message if schemaless_proto accepts it, and as
    escaped bytes otherwise.

    Nested values are decoded as they are written, to MAX_PROTO_NESTING levels; deeper ones are
    written as escaped bytes. A message that fails to render for any other reason is written as
    hex, so one odd record can't cost its caller every other record."""
    try:
        return '\n'.join(_message_to_lines(message, 0))
    except Exception as e:
        log.warning(f' - Could not render a protobuf message ({describe_exception(e)}); writing it as hex')
        return f'Raw value: {message.SerializeToString().hex()}'


def read_varint(source):
    result = 0
    bytes_used = 0
    for read in source:
        result |= ((read & 0x7F) << (bytes_used * 7))
        bytes_used += 1
        if (read & 0x80) != 0x80:
            return result, bytes_used


def read_string(input_bytes, ptr):
    length = struct.unpack('<i', input_bytes[ptr:ptr+4])[0]
    ptr += 4
    end_ptr = ptr+length
    string_value = input_bytes[ptr:end_ptr]
    while end_ptr % 4 != 0:
        end_ptr += 1

    return string_value.decode(), end_ptr


def read_int32(input_bytes, ptr):
    value = struct.unpack('<i', input_bytes[ptr:ptr + 4])[0]
    return value, ptr + 4


def read_int64(input_bytes, ptr):
    value = struct.unpack('<Q', input_bytes[ptr:ptr + 8])[0]
    return value, ptr + 8


def _get_banner(triangle_char='▼'):
    return r'''
 _                 _             _     _
| |    {t}          | |    {t}      | |   | |
| |__  _ _ __   __| |___ _  __ _| |__ | |_
| '_ \| | '_ \ / _` / __| |/ _` | '_ \| __|
| | | | | | | | (_| \__ \ | (_| | | | | |_
|_| |_|_|_| |_|\__,_|___/_|\__, {t}_| |_|\__|
                            __/ |
     by ryan@hindsig.ht    |___/  v{v}
'''.format(t=triangle_char, v=__version__)


banner = _get_banner('▼')


def _supports_unicode():
    """Check if stdout encoding supports Unicode characters like ▼."""
    import sys
    try:
        encoding = getattr(sys.stdout, 'encoding', None) or 'utf-8'
        '▼'.encode(encoding)
        return True
    except (UnicodeEncodeError, LookupError):
        return False


def default_work_dir():
    """Where the log and the temp directory go when no path is given for them.

    A packaged exe keeps them beside itself: it is often started by double-clicking,
    and the working directory is then wherever the shell happened to be. Run any other
    way, it is the working directory. It used to be the directory of the script, which
    after a pip install is the environment's bin or Scripts folder, or site-packages:
    not where anyone looks for a log, and not always writable.
    """
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    return os.getcwd()


def make_stdout_resilient():
    """Degrade unencodable characters on stdout instead of raising.

    A redirected stdout on Windows is cp1252, and the progress display renders from
    inside whatever parser is running, so a write that raises there is caught by that
    parser's `except` and reported as an unreadable artifact. That silently cost 954
    Session Storage records. Returns whether the stream was adjusted.
    """
    if not hasattr(sys.stdout, 'reconfigure'):
        return False
    try:
        sys.stdout.reconfigure(errors='backslashreplace')
    except (AttributeError, ValueError, OSError):
        return False
    return True


class GuardedStdout:
    """stdout for the command line, where a write that fails loses only what it wrote.

    Once a pipe's reader has gone (`hindsight.py ... | head`), or a redirect has filled
    its disk, every later write to stdout raises. Without this the first heading printed
    after that ends the run, before the plugins run and before the report is written to
    its file. The first failure is logged; after it stdout takes nothing more. Anything
    else is passed to the stream it wraps.
    """

    def __init__(self, stream):
        self._stream = stream
        self.failed = False

    def write(self, text):
        if self.failed:
            return len(text)
        try:
            return self._stream.write(text)
        except (OSError, ValueError):  # ValueError: a closed stream
            self._fail()
            return len(text)

    def flush(self):
        if self.failed:
            return
        try:
            self._stream.flush()
        except (OSError, ValueError):
            self._fail()

    def _fail(self):
        self.failed = True
        log.warning('Could not write to stdout; the run goes on and its output files are '
                    'still written', exc_info=True)
        # Point the descriptor at the null device, so the interpreter's own flush of
        # what is still buffered, at exit, does not fail on it again.
        try:
            null = os.open(os.devnull, os.O_WRONLY)
            try:
                os.dup2(null, self._stream.fileno())
            finally:
                os.close(null)
        except (AttributeError, OSError, ValueError):
            pass

    def __getattr__(self, name):
        return getattr(self._stream, name)


def stdout_failed():
    """Whether stdout is a GuardedStdout that has stopped taking writes, so anything
    printed since has not been seen."""
    return getattr(sys.stdout, 'failed', False) is True


def guard_stdout():
    """Wrap sys.stdout in GuardedStdout, once. For the command line, which owns the
    process's stdout; a library caller keeps its own."""
    if sys.stdout is not None and not isinstance(sys.stdout, GuardedStdout):
        sys.stdout = GuardedStdout(sys.stdout)
    return sys.stdout


def get_rich_banner():
    """
    Returns a colored version of the banner using Rich Text.
    - Dim for outline characters
    - White for attribution text
    - Green for ▼ (or * if the output encoding cannot take it) and . characters
    """
    import rich.text
    import re

    # Fall back to plain ASCII. This happens when stdout is redirected on Windows and
    # is cp1252, and whatever reads those bytes next may assume another encoding: a
    # cp1252 bullet came out as a different character in a PowerShell pipe and as an
    # invalid byte to anything expecting UTF-8. ASCII reads the same in all of them.
    triangle_char = '▼' if _supports_unicode() else '*'
    current_banner = _get_banner(triangle_char)

    banner_lines = current_banner.rstrip('\n').split('\n')[1:]  # [1:] to skip first empty line from triple quote
    colored_text = rich.text.Text()

    for line in banner_lines:
        if 'by ryan@' in line:
            # Special handling for attribution line
            match = re.match(r'^(\s*)(by ryan@hindsig)(\.)(ht)(\s+)(\|___/)(\s+)(v\S+)(\s*)$', line)
            if match:
                colored_text.append(match.group(1), style="dim")      # leading spaces
                colored_text.append(match.group(2), style="white")    # by ryan@hindsig
                colored_text.append(match.group(3), style="green")    # .
                colored_text.append(match.group(4), style="white")    # ht
                colored_text.append(match.group(5), style="dim")      # spaces
                colored_text.append(match.group(6), style="dim")      # |___/
                colored_text.append(match.group(7), style="dim")      # spaces
                colored_text.append(match.group(8), style="white")    # version
                colored_text.append(match.group(9), style="dim")      # trailing spaces
            else:
                colored_text.append(line, style="dim")
        else:
            for char in line:
                if char in ('▼', '*'):
                    colored_text.append(char, style="green")
                else:
                    colored_text.append(char, style="dim")
        colored_text.append('\n')

    return colored_text