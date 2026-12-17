###################################################################################################
#
# generic_timestamps.py
#   If cookie data looks like it might be a timestamp, try to decode it
#
# Plugin Author: Ryan Benson (ryan@hindsig.ht)
#
###################################################################################################

import re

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
    from pyhindsight.utils import friendly_date, to_datetime
    import re
    if analysis_session is None:
        return

    timestamp_re = re.compile(r'^(1(\d{9}|\d{12}|\d{16}))$')
    global parsedItems
    parsedItems = 0

    def decode(item, value):
        """Set an interpretation if the value looks like a timestamp. Returns 1 if it did."""
        m = re.search(timestamp_re, value)
        digits = m.group(0) if m else find_labelled_timestamp(value)
        if not digits:
            return 0
        # This is a guess, so digits that don't convert are not called a timestamp.
        guess = to_datetime(int(digits), quiet=True, none_on_failure=True)
        if guess is None:
            return 0
        item.interpretation = friendly_date(guess) + ' [potential timestamp]'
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

        stored = getattr(item, 'value_obj', None)
        if isinstance(stored, str) and timestamp_re.search(stored):
            # An IndexedDB value renders as JSON, which puts a string in quotes.
            value = stored
        elif isinstance(stored, float) and stored.is_integer():
            # JavaScript has one number type, and a whole number too long for 32 bits
            # is stored as a double: 1619905544905 renders as 1619905544905.0.
            value = str(int(stored))
        elif getattr(item, 'has_value_obj', False) and not isinstance(stored, (int, float)) \
                and not item.value_contains('timestamp'):
            # An IndexedDB value is rendered from its deserialized object on access,
            # which is slow for a large one. Nothing in this one can match.
            continue
        else:
            value = item.value
        if not isinstance(value, str):
            # Deleted records carry None in place of a value.
            continue

        parsedItems += decode(item, value)

    # Description of what the plugin did
    return "{} timestamps parsed".format(parsedItems)
