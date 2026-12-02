"""Say when Chrome has grown a value that Hindsight doesn't decode yet.

Columns like downloads.danger_type hold a number whose meaning lives in a Chromium enum,
and Chrome adds to those enums every few releases: the danger types have gone from 9 to
25 since 2019, and Chrome 140 added two visit sources. A value Hindsight doesn't know
comes out of a report as "[Error - Unknown Danger Code: 24]", and nothing says so until
someone looks at a profile that has one.

This compares pyhindsight/chrome_enums.py against what hindsig.ht reads from the Chromium
source at every Chrome release. The "Check Chrome enum coverage" workflow runs it weekly
and keeps one issue up to date with what it finds.

    python tools/check_chrome_enum_coverage.py              # read the published data
    python tools/check_chrome_enum_coverage.py --data PATH  # read a local chrome-enums.json
    python tools/check_chrome_enum_coverage.py --markdown PATH  # write the list as an issue body

Exits 1 when Chrome has a value Hindsight doesn't decode, 0 otherwise. A value Hindsight
decodes that Chrome no longer has is listed but doesn't fail: Hindsight reads old profiles
and old values are worth keeping.

Standard library only.
"""
import argparse
import json
import pathlib
import sys
import urllib.error
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from pyhindsight import __version__, chrome_enums  # noqa: E402

PUBLISHED = 'https://hindsig.ht/resources/chrome-enums.json'

# hindsig.ht turns away urllib's default "Python-urllib/3.x" agent with a 403.
USER_AGENT = f'Hindsight/{__version__} (chrome enum coverage check)'


def load(source):
    """The Chrome enum data, from a local path or a URL."""
    if not str(source).startswith(('http://', 'https://')):
        return json.loads(pathlib.Path(source).read_text(encoding='utf-8'))
    request = urllib.request.Request(source, headers={'User-Agent': USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read().decode('utf-8'))


def current_values(entry):
    """{number: name} for the values a name means at the newest release the data covers.

    A name that only repeats another's number, or that marks a bound rather than a value,
    isn't something to decode.
    """
    newest = entry['read'][1]
    return {value['value']: value for value in entry['values']
            if value['first'] <= newest <= value['last']
            and not value.get('alias_of') and not value.get('sentinel')}


def retired_values(entry, numbers):
    """{number: the newest release that had it} for numbers the data knows but no longer has."""
    retired = {}
    for value in entry['values']:
        if value['value'] in numbers and value['value'] not in retired:
            retired[value['value']] = value['last']
        elif value['value'] in numbers:
            retired[value['value']] = max(retired[value['value']], value['last'])
    return retired


def compare(data):
    """(missing, retired, notes): what Hindsight doesn't decode, and what Chrome dropped."""
    missing, retired, notes = {}, {}, []
    for name, table in chrome_enums.CHROMIUM_ENUMS.items():
        entry = data['enums'].get(name)
        if not entry:
            notes.append(f'{name}: not in the data, so it could not be checked')
            continue
        known = {number for number in table if isinstance(number, int)}
        current = current_values(entry)
        new = sorted(number for number in current if number not in known)
        if new:
            missing[name] = [current[number] for number in new]
        gone = sorted(number for number in known if number not in current)
        if gone:
            retired[name] = retired_values(entry, set(gone))
    return missing, retired, notes


def as_text(data, missing, retired, notes):
    """What to print."""
    lines = [f"Chrome enum data generated {data.get('generated', 'unknown')}."]
    for note in notes:
        lines.append(f'Note: {note}')
    if not missing:
        lines.append('Hindsight decodes every value Chrome currently defines.')
    for name, values in missing.items():
        entry = data['enums'][name]
        lines.append(f'\n{name}: {len(values)} value(s) Hindsight does not decode '
                     f'(read through Chrome {entry["read"][1]})')
        for value in values:
            lines.append(f'  {value["value"]:>11}  {value["name"]}   new in Chrome {value["first"]}')
            if value.get('doc'):
                lines.append(f'               {value["doc"]}')
    for name, numbers in retired.items():
        listed = ', '.join(f'{number} (last in Chrome {last})' for number, last in sorted(numbers.items()))
        lines.append(f'\n{name}: Hindsight decodes {listed}, which Chrome no longer defines. '
                     f'Worth keeping for older profiles.')
    return '\n'.join(lines)


def as_markdown(data, missing, retired, notes):
    """The same as an issue body."""
    lines = ['Chrome has values that `pyhindsight/chrome_enums.py` does not decode. '
             'A profile with one of these shows an error string in the report instead of a meaning.',
             '',
             f"Read from the Chromium source at each release, data generated {data.get('generated', 'unknown')}.",
             '']
    for name, values in missing.items():
        entry = data['enums'][name]
        source = entry['paths'][-1][0][0] if entry.get('paths') else ''
        lines += [f'### {name}', '', '| Value | Name | Added in | What Chromium says |',
                  '| --- | --- | --- | --- |']
        for value in values:
            doc = (value.get('doc') or '').replace('|', r'\|')
            lines.append(f'| {value["value"]} | `{value["name"]}` | Chrome {value["first"]} | {doc} |')
        if source:
            lines += ['', f'Source: `{source}`']
        lines.append('')
    for name, numbers in retired.items():
        listed = ', '.join(f'`{number}` (last in Chrome {last})' for number, last in sorted(numbers.items()))
        lines.append(f'Hindsight also decodes {listed} for **{name}**, which Chrome no longer defines. '
                     f'Those are worth keeping: Hindsight reads old profiles.')
    for note in notes:
        lines.append(f'Note: {note}')
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--data', default=PUBLISHED, help=f'a local chrome-enums.json (default: {PUBLISHED})')
    parser.add_argument('--markdown', type=pathlib.Path, help='write the findings to this file as an issue body')
    args = parser.parse_args(argv)

    try:
        data = load(args.data)
    except (urllib.error.URLError, OSError, ValueError) as error:
        print(f'Could not read the Chrome enum data from {args.data}: {error}')
        return 2

    missing, retired, notes = compare(data)
    print(as_text(data, missing, retired, notes))
    if args.markdown and missing:
        args.markdown.write_text(as_markdown(data, missing, retired, notes) + '\n', encoding='utf-8')
    return 1 if missing else 0


if __name__ == '__main__':
    sys.exit(main())
