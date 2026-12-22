###################################################################################################
#
# generic_timestamps.py
#   If cookie or web storage data looks like it might hold a timestamp, try to decode it
#
# Plugin Author: Ryan Benson (ryan@hindsig.ht)
#
###################################################################################################

import datetime
import functools
import json
import re

from pyhindsight.utils import to_datetime

# Config
friendlyName = "Generic Timestamp Decoder"
description = "Attempts to detect and decode potential epoch second, epoch millisecond, and Webkit timestamps"
artifactTypes = ("cookie (created)", "cookie (accessed)", "local storage", "indexeddb")
remoteLookups = 0
browser = "Chrome"
browserVersion = 1
version = "20261216"
parsedItems = 0

_TEN_DIGITS_RE = re.compile(r'\d{10}')
_TIMESTAMP_DIGITS_RE = re.compile(r'\d{10,17}')

# A number is only called a time if it falls in this window: from the year Chrome was first
# released, to far enough ahead for most expiry times.
_EARLIEST = datetime.datetime(2008, 1, 1, tzinfo=datetime.UTC)
_LATEST = datetime.datetime(2040, 1, 1, tzinfo=datetime.UTC)

# The words of a field name that say its value is a time, and the ones that say it's when
# something will expire. "Ms" is here for names like lastUseMs.
_TIME_WORDS = frozenset((
    'timestamp', 'ts', 'time', 'date', 'datetime', 'created', 'creation', 'updated', 'modified', 'accessed',
    'visited', 'ctime', 'mtime', 'ms'))
_EXPIRY_WORDS = frozenset(('expires', 'expiry', 'expiration', 'expire'))
# These say it only after "last" or "first": lastVisit, but not visit.
_LAST_WORDS = frozenset(('visit', 'update', 'fetched', 'persisted', 'interaction', 'seen', 'used', 'sync', 'login'))
# A name with one of these can hold a length of time, and 14 to 25 days in milliseconds is as
# long as a time in seconds. A time in milliseconds is longer, so those still count.
_DURATION_WORDS = frozenset(('ms', 'millis', 'milliseconds', 'duration', 'interval', 'timeout', 'ttl'))
# Whole names that don't say time, but whose values that are as long as one nearly always are.
_SHORT_NAMES = frozenset(('t', 'e'))
# lastAccessed -> last, Accessed; HTTPDate -> HTTP, Date; created_at -> created, at.
_WORD_RE = re.compile(r'[A-Z]+(?![a-z])|[A-Z]?[a-z]+')
# A time's length in seconds, milliseconds, microseconds and WebKit microseconds.
_TIME_RE = re.compile(r'[12](?:\d{9}|\d{12}|\d{15})|1\d{16}')

_JSON_START_RE = re.compile(r'[ \t\r\n]*[{\[]')

# What the IndexedDB readers and JSON give for a value that holds others.
_CONTAINERS = frozenset((dict, list, tuple, set, frozenset))

# How well a field's name says its value is the time of an event; lower is better.
_NAMED_TIMESTAMP, _NAMED_TIME, _NAMED_EXPIRY, _SHORT_NAME, _LABEL_IN_TEXT = range(5)


def _words(name):
    return {word.lower() for word in _WORD_RE.findall(name)}


@functools.lru_cache(maxsize=100_000)
def _rank_name(name):
    """One of the ranks above, or None if the name isn't one a time would have."""
    words = _words(name)
    if words & _EXPIRY_WORDS:
        return _NAMED_EXPIRY
    if 'timestamp' in name.lower():
        return _NAMED_TIMESTAMP
    if words & _TIME_WORDS or name.endswith(('At', '_at')) or (
            words & _LAST_WORDS and words & {'last', 'first'}):
        return _NAMED_TIME
    if name in _SHORT_NAMES:
        return _SHORT_NAME
    return None


def _plausible_time(digits):
    """The datetime the digits convert to, or None if they don't or it's outside the window."""
    number = float(digits) if '.' in digits else int(digits)
    guess = to_datetime(number, quiet=True, none_on_failure=True)
    return guess if guess is not None and _EARLIEST <= guess < _LATEST else None


def _time_digits(value):
    """The digits of a value that is as long as a time and is a plausible one, or None.
    Any fraction is kept: it's part of the time that was stored."""
    fraction = ''
    if isinstance(value, float):
        # How JavaScript stores a number this large.
        if not 1e9 <= value < 1e17:
            return None
        if not value.is_integer():
            fraction = '.' + f'{value!r}'.partition('.')[2]
        value = int(value)
    elif isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    elif isinstance(value, int) and not 10 ** 9 <= value < 10 ** 17:
        return None
    digits = str(value).lstrip('0')  # some sites pad a time kept as text
    if not _TIME_RE.fullmatch(digits) or _plausible_time(digits + fraction) is None:
        return None
    return digits + fraction


def _trim_fraction(friendly, digits):
    """A formatted time without the zeros friendly_date added past the precision of the digits.
    Only for digits with a fraction: 1619905544.5 is .5 of a second, not .500."""
    whole, _, fraction = digits.partition('.')
    if not fraction:
        return friendly
    # 10 digits are seconds, 13 are milliseconds and 16 or 17 are microseconds.
    decimals = {10: 0, 13: 3}.get(len(whole), 6) + len(fraction)
    start, dot, shown = friendly.partition('.')
    return start + dot + shown[:decimals]


def _parse_json(text):
    """The dict or list a string holds as JSON, or None."""
    if _JSON_START_RE.match(text):
        try:
            return json.loads(text)
        except (ValueError, RecursionError):
            pass
    return None


def find_time_field(value):
    """The digits of the field in a dict or list that best says when something happened.

    A field counts when its own name is one a time would have and its value is a plausible one.
    Looks at any depth, and in strings that hold JSON. Of the best named fields, the first one
    found is used, and an object's own fields are looked at before those of objects inside it.
    None if there are none.
    """
    best = best_rank = None
    seen = set()
    # Kept until the end: once freed, an object's id could be given to a later one, which would
    # then look like it had been seen.
    all_parsed = []
    stack = [value]
    while stack:
        value = stack.pop()
        kind = type(value)
        if kind is str:
            parsed = _parse_json(value)
            if parsed is not None:
                all_parsed.append(parsed)
                stack.append(parsed)
            # Only with no field found yet, since this is a looser guess than any of them.
            elif best is None and 'timestamp' in value:
                best, best_rank = _time_digits(find_labelled_timestamp(value)), _LABEL_IN_TEXT
        elif kind in _CONTAINERS:
            if id(value) in seen:
                continue
            seen.add(id(value))
            if kind is tuple and value and type(value[0]) in (int, float):
                # A typed array: only numbers, and sometimes a million of them.
                continue
            children = value
            if kind in (set, frozenset):
                # A set has no order of its own, and the same evidence should always read the same.
                children = sorted(c for c in value if type(c) is str) + [c for c in value if type(c) in _CONTAINERS]
            elif kind is dict:
                children = value.values()
                for name, item in value.items():
                    if type(name) is not str:
                        continue
                    rank = _rank_name(name)
                    if rank is None or (best is not None and rank >= best_rank):
                        continue
                    digits = _time_digits(item)
                    if digits and len(digits.partition('.')[0]) == 10 and _words(name) & _DURATION_WORDS:
                        continue
                    if digits:
                        if rank == _NAMED_TIMESTAMP:
                            return digits
                        best, best_rank = digits, rank
            # Reversed, so that the first comes off the stack first.
            stack.extend([c for c in children if type(c) is str or type(c) in _CONTAINERS][::-1])
    return best


def find_labelled_timestamp(value):
    """The digits re.search(r'timestamp.*?(\\d{10,17})', value) would capture, or None.

    Found in linear time. The regex is quadratic: each "timestamp" with no ten-digit run
    after it on its line scans to the end of the line, so a long value holding many of
    them took minutes (540,000 characters: six). IndexedDB and Local Storage values are
    not truncated.

    Same result: '.' stops at a newline, so a match lies within one line, and in a line
    the first "timestamp" reaches every digit run a later one does. Its lazy gap stops at
    the first position from which ten digits follow, and the group takes up to 17.
    """
    for line in value.split('\n'):
        start = line.find('timestamp')
        if start < 0:
            continue
        digits = _TEN_DIGITS_RE.search(line, start + len('timestamp'))
        if digits:
            return _TIMESTAMP_DIGITS_RE.match(line, digits.start()).group(0)
    return None


def plugin(analysis_session=None):
    from pyhindsight.utils import friendly_date
    if analysis_session is None:
        return

    timestamp_re = re.compile(r'^(1(\d{9}|\d{12}|\d{16}))$')
    global parsedItems
    parsedItems = 0

    def decode(item, value):
        """Set an interpretation if the value looks like a timestamp. Returns 1 if it did."""
        m = re.search(timestamp_re, value)
        return interpret(item, m.group(0) if m else find_labelled_timestamp(value))

    def interpret(item, digits):
        if not digits:
            return 0
        # This is a guess, so digits that aren't a plausible time are not called a timestamp.
        guess = _plausible_time(digits)
        if guess is None:
            return 0
        item.interpretation = _trim_fraction(friendly_date(guess), digits) + ' [potential timestamp]'
        return 1

    for item in analysis_session.parsed_artifacts:
        if item.row_type.startswith(artifactTypes):
            if item.interpretation is None:
                parsedItems += decode(item, item.value)

    # 'local storage' and 'indexeddb' rows live in parsed_storage, never in
    # parsed_artifacts, so naming them in artifactTypes did nothing on its own: this
    # plugin had only ever seen cookies, and ls_timestamp_re -- written for Local
    # Storage -- had never once run against a Local Storage value.
    for item in analysis_session.parsed_storage:
        if not item.row_type.startswith(artifactTypes):
            continue
        if item.interpretation is not None:
            continue

        # An IndexedDB value is searched as the object it is, since writing it out as JSON
        # is slow for a large one.
        stored = item.value_obj if getattr(item, 'has_value_obj', False) else item.value
        if isinstance(stored, float):
            # JavaScript has one number type, and a whole number too long for 32 bits
            # is stored as a double: 1619905544905 renders as 1619905544905.0.
            digits = _time_digits(stored)
            parsedItems += interpret(item, digits if digits and digits.startswith('1') else None)
            continue
        if isinstance(stored, int):
            stored = str(stored) if abs(stored) < 10 ** 17 else ''
        if isinstance(stored, str):
            parsed = _parse_json(stored)
            if parsed is None:
                parsedItems += decode(item, stored)
                continue
            stored = parsed
        # None for a deleted record, or one whose value could not be read, finds nothing.
        parsedItems += interpret(item, find_time_field(stored))

    # The names came from this profile, so don't hold them once it's done.
    _rank_name.cache_clear()

    # Description of what the plugin did
    return "{} timestamps parsed".format(parsedItems)
