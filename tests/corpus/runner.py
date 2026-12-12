"""Run Hindsight over a corpus root and reduce the result to a comparable baseline.

The manual procedure this replaces: parse a set of real profiles before and after a
change, then diff the counts, labels and statuses. That has caught things no unit test
did (a whole Session Storage artifact vanishing on Windows, four parsers silently
dropping stores), and it existed only as something a human remembered to do.

Shared by `generate_baselines.py` and `tests/test_corpus_e2e.py`, so the numbers a
baseline records and the numbers a test compares are produced by the same code.

Plugins are deliberately not run. They add `interpretation` values, and at least one
makes an outbound network call, so including them would make the baseline depend on a
third party being up and unchanged.
"""

import collections
import datetime
import json
import os
import pathlib
import tempfile
import zoneinfo

from pyhindsight.analysis import AnalysisSession
from pyhindsight.artifact_filter import ArtifactFilter
from pyhindsight.utils import normalize_profile_path


def _relative_profile(profile_path, root):
    """Profile path as a stable, portable key.

    `artifact_results` is keyed by the absolute path the run was given, which differs on
    every machine and between operating systems. Baselines have to survive that, so the
    key becomes a forward-slashed path relative to the corpus root.

    Profile paths are normalized at discovery (absolute, native separators), so the root
    goes through the same normalization before the prefix is compared. Without it a
    relative root, as CI passes, never matches and every key keeps the runner's path.
    """
    normalized = str(profile_path).replace('\\', '/')
    root = normalize_profile_path(str(root)).replace('\\', '/').rstrip('/')
    if normalized.startswith(root):
        normalized = normalized[len(root):]
    return normalized.strip('/')


def run_root(root, temp_dir=None):
    """Parse one corpus root and return its baseline as a plain dict.

    `root` is a directory Hindsight is pointed at; it finds the profiles beneath it. One
    root can hold several profiles and more than one browser, which is the point: it
    exercises recursive discovery and mixed-browser dispatch as well as the parsers.
    """
    root = pathlib.Path(root)
    session = AnalysisSession()
    session.input_path = str(root)
    session.selected_output_format = 'jsonl'
    session.artifact_filter = ArtifactFilter.from_selectors(None, None)
    session.browser_type = None
    session.timezone = zoneinfo.ZoneInfo('UTC')
    session.no_copy = False

    with tempfile.TemporaryDirectory(dir=temp_dir) as scratch:
        session.temp_dir = os.path.join(scratch, 'temp')
        session.log_path = os.path.join(scratch, 'hindsight.log')
        session.output_name = os.path.join(scratch, 'out')

        if not session.run():
            raise RuntimeError(f'{root.name}: run failed ({session.fatal_error})')

        # data_type is assigned by the JSONL encoder rather than carried on the item, so
        # counting it means writing the output. Per-data_type counts are what caught the
        # Session Storage regression: the total alone moved by less than 2%.
        jsonl_path = os.path.join(scratch, 'out.jsonl')
        session.generate_jsonl(jsonl_path)
        data_types = collections.Counter()
        rows_by_type = collections.defaultdict(_new_field_stats)
        root_prefix = normalize_profile_path(str(root)).replace('\\', '/').rstrip('/')
        total = 0
        with open(jsonl_path, encoding='utf-8') as f:
            for line in f:
                if line.strip():
                    record = json.loads(line)
                    data_type = record.get('data_type', '<none>')
                    data_types[data_type] += 1
                    _add_row(rows_by_type[data_type], record, root_prefix)
                    total += 1

    profiles = {}
    for profile_path, results in session.artifact_results.items():
        key = _relative_profile(profile_path, root)
        profiles[key] = {
            'browser': session.detected_profile_families.get(profile_path),
            'artifacts': {
                name: {
                    'count': result.count,
                    'status': result.status,
                    'unparsed_sources': result.unparsed_sources,
                    'unparsed_records': result.unparsed_records,
                }
                for name, result in sorted(results.items())
            },
        }

    return {
        'root': root.name,
        'total_records': total,
        'data_types': dict(sorted(data_types.items())),
        'fields': {
            name: _finalize_field_stats(stats)
            for name, stats in sorted(rows_by_type.items())
        },
        'profiles': dict(sorted(profiles.items())),
    }


def _stable_value(value, root_prefix):
    """A string value with the corpus root removed, so lengths do not depend on the checkout.

    Paths in the output use the separators of the OS that wrote them, so the comparison
    is made on a forward-slashed copy. A baseline generated on Windows is compared on
    Linux in CI, and a backslashed Windows path would otherwise keep its full prefix.
    The root must end at a separator: `/data/corpus-old` is not under `/data/corpus`.
    """
    if not root_prefix:
        return value
    slashed = value.replace('\\', '/')
    if slashed == root_prefix or slashed.startswith(root_prefix + '/'):
        return '<corpus>' + value[len(root_prefix):]
    return value


# Provenance rather than evidence: `parser` is `hindsight/<version>`, so its length moves
# with the version number. write_baseline() already treats a version bump as not a
# regression, and the field's presence is still counted.
_LENGTH_EXCLUDED = frozenset({'parser'})


def _new_field_stats():
    """Accumulator for one data_type: no decoded row is retained."""
    return {'rows': 0, 'presence': {}, 'lengths': {}}


def _add_row(stats, row, root_prefix):
    stats['rows'] += 1
    for key, value in row.items():
        stats['presence'][key] = stats['presence'].get(key, 0) + 1
        if isinstance(value, str) and key not in _LENGTH_EXCLUDED:
            stats['lengths'].setdefault(key, []).append(
                len(_stable_value(value, root_prefix))
            )


def _field_stats(rows, root_prefix=''):
    """Per-field presence and length statistics for one data_type.

    Counts prove a parser still finds rows; they say nothing about whether the
    values are intact. A field that starts arriving truncated keeps every count
    identical, which is how the autofill values were cut to 50 characters
    without a single test moving. Presence, a max length and a median make that
    visible.
    """
    stats = _new_field_stats()
    for row in rows:
        _add_row(stats, row, root_prefix)
    return _finalize_field_stats(stats)


def _finalize_field_stats(stats):
    out = {
        'rows': stats['rows'],
        'keys': dict(sorted(stats['presence'].items())),
        'max_len': {},
        'median_len': {},
    }
    for key, lengths in stats['lengths'].items():
        ordered = sorted(lengths)
        middle = len(ordered) // 2
        if len(ordered) % 2:
            median = ordered[middle]
        else:
            median = (ordered[middle - 1] + ordered[middle]) // 2
        out['max_len'][key] = ordered[-1]
        out['median_len'][key] = median
    return out


def _field_diff(exp_fields, act_fields):
    """Differences in field presence and string lengths between two baselines."""
    problems = []
    for data_type in sorted(set(exp_fields) | set(act_fields)):
        before = exp_fields.get(data_type)
        after = act_fields.get(data_type)
        if before is None:
            problems.append(f'{data_type}: field statistics appeared')
            continue
        if after is None:
            problems.append(f'{data_type}: field statistics no longer reported')
            continue
        # A row count change is already reported from data_types, so it is not repeated.
        exp_presence = before.get('keys', {})
        act_presence = after.get('keys', {})
        for gone in sorted(set(exp_presence) - set(act_presence)):
            problems.append(f'{data_type}: field no longer present: {gone}')
        for new in sorted(set(act_presence) - set(exp_presence)):
            problems.append(f'{data_type}: new field: {new}')
        for key in sorted(set(exp_presence) & set(act_presence)):
            if exp_presence[key] != act_presence[key]:
                problems.append(
                    f'{data_type}.{key}: presence {exp_presence[key]} -> {act_presence[key]}'
                )
        exp_len, act_len = before.get('max_len', {}), after.get('max_len', {})
        # A field that vanished or appeared outright is reported above; here only a
        # field that is still present but stopped or started holding strings.
        for gone in sorted((set(exp_len) - set(act_len)) & set(act_presence)):
            problems.append(f'{data_type}.{gone}: no longer holds a string')
        for new in sorted((set(act_len) - set(exp_len)) & set(exp_presence)):
            problems.append(f'{data_type}.{new}: now holds a string')
        for key in sorted(set(exp_len) & set(act_len)):
            if exp_len[key] != act_len[key]:
                problems.append(f'{data_type}.{key}: max length {exp_len[key]} -> {act_len[key]}')
            exp_med = before.get('median_len', {}).get(key)
            act_med = after.get('median_len', {}).get(key)
            if exp_med is not None and act_med is not None and exp_med != act_med:
                problems.append(
                    f'{data_type}.{key}: median length {exp_med} -> {act_med}'
                )
    return problems


def diff(expected, actual):
    """Return a list of human-readable differences, empty when the two agree.

    Deliberately verbose about *what* moved rather than dumping both dicts: the useful
    output of a failure is "chrome:session_storage:entry 678 -> 0", which names the
    artifact to go and look at.
    """
    problems = []

    if expected['total_records'] != actual['total_records']:
        problems.append(
            f"total records {expected['total_records']} -> {actual['total_records']}")

    exp_types, act_types = expected['data_types'], actual['data_types']
    for name in sorted(set(exp_types) | set(act_types)):
        before, after = exp_types.get(name, 0), act_types.get(name, 0)
        if before != after:
            problems.append(f'{name} {before} -> {after}')

    # Old baselines predate field statistics; comparing only when both sides carry
    # them keeps a corpus run green without regenerating every file first.
    if 'fields' in expected and 'fields' in actual:
        problems.extend(_field_diff(expected['fields'], actual['fields']))

    exp_profiles, act_profiles = expected['profiles'], actual['profiles']
    for missing in sorted(set(exp_profiles) - set(act_profiles)):
        problems.append(f'profile no longer found: {missing}')
    for added in sorted(set(act_profiles) - set(exp_profiles)):
        problems.append(f'unexpected profile: {added}')

    for name in sorted(set(exp_profiles) & set(act_profiles)):
        before, after = exp_profiles[name], act_profiles[name]
        if before['browser'] != after['browser']:
            problems.append(
                f"{name}: detected as {before['browser']} -> {after['browser']}")
        exp_art, act_art = before['artifacts'], after['artifacts']
        for gone in sorted(set(exp_art) - set(act_art)):
            problems.append(f'{name}: artifact no longer reported: {gone}')
        for new in sorted(set(act_art) - set(exp_art)):
            problems.append(f'{name}: new artifact reported: {new}')
        for artifact in sorted(set(exp_art) & set(act_art)):
            for field in ('count', 'status', 'unparsed_sources', 'unparsed_records'):
                b, a = exp_art[artifact][field], act_art[artifact][field]
                if b != a:
                    problems.append(f'{name}: {artifact} {field} {b} -> {a}')

    return problems


def write_baseline(baseline, path, hindsight_version):
    """Write a baseline, stamped with what produced it.

    The version and date are provenance for a human reading a diff; `diff()` never
    compares them, because a version bump is not a regression.
    """
    payload = dict(baseline)
    payload['generated_by'] = {
        'hindsight_version': hindsight_version,
        'generated_utc': datetime.datetime.now(datetime.timezone.utc)
                                 .strftime('%Y-%m-%dT%H:%M:%SZ'),
    }
    with open(path, 'w', encoding='utf-8', newline='\n') as f:
        json.dump(payload, f, indent=2, sort_keys=True)
        f.write('\n')


def load_baseline(path):
    with open(path, encoding='utf-8') as f:
        return json.load(f)
