"""Refresh pyhindsight/browsers/firefox_schema_versions.py from Firefox's release tags.

Firefox records each SQLite database's schema version in the file itself (PRAGMA
user_version). Hindsight maps the number back to the Firefox versions that write it,
which narrows down the version that last opened a profile. This script builds that map
by reading each database's schema version constant from the Firefox source as of each
version's last release.

    python tools/update_firefox_schema_versions.py          # read new releases, rewrite the data
    python tools/update_firefox_schema_versions.py --check  # exit 1 if the data is out of date
    python tools/update_firefox_schema_versions.py --full   # re-read every release

Tags never change, so a refresh only reads Firefox versions that are new, or that have a
newer release, since the data was last written.

Every database here exists in every version read, so one that can't be found means its
source file moved. The script says which database and exits 1. Find the file's new path,
add it to DATABASES below, and rerun.

The source is Mozilla's GitHub repository. Its tags start at Firefox 13, and it has no
release tags for most versions before 46, so for those the schema versions come from the
nearest tag there is (see pick_release_tags). The older tags are on hg.mozilla.org, which
refuses scripted requests.

Needs git (for listing tags) and network access.
"""
import argparse
import concurrent.futures
import datetime
import pathlib
import re
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import update_chromium_schema_versions as chromium_tool  # noqa: E402

REPOSITORY = 'https://github.com/mozilla-firefox/firefox'
RAW_FILES = 'https://raw.githubusercontent.com/mozilla-firefox/firefox'
DATA_MODULE = pathlib.Path(__file__).resolve().parent.parent / 'pyhindsight' / 'browsers' / 'firefox_schema_versions.py'

# Where each database's schema version constant has lived, newest location first. At
# each release the first of these that exists and defines the constant is used.
#
# Only databases Firefox opens, and so migrates, every time it starts. Others can be
# left at an older schema than the Firefox that last ran: caches.sqlite is migrated one
# site at a time, when that site next uses it. (caches.sqlite can't be placed by its
# number anyway: Firefox 57 gave schema 27 the number 25, see dom/cache/DBSchema.cpp.)
DATABASES = {
    'places.sqlite': [
        'toolkit/components/places/nsINavHistoryService.idl',
        'toolkit/components/places/Database.h',
    ],
    'cookies.sqlite': [
        'netwerk/cookie/CookiePersistentStorage.cpp',
        'netwerk/cookie/nsCookieService.cpp',
    ],
    'permissions.sqlite': [
        'extensions/permissions/PermissionManager.cpp',
        'extensions/permissions/nsPermissionManager.cpp',
        'extensions/cookie/nsPermissionManager.cpp',
    ],
}

# "#define COOKIES_SCHEMA_VERSION 7", "constexpr auto COOKIES_SCHEMA_VERSION = 12;" and
# "const unsigned long DATABASE_SCHEMA_VERSION = 75;".
VERSION_RE = re.compile(r'\b(?:DATABASE|COOKIES|HOSTS)_SCHEMA_VERSION\s*=?\s*(\d+)\b')

# Tags for one Firefox version, best first: its releases, its ESR releases, the end of
# its release branch, its betas, the end and start of its beta branch, and the point
# where it left the main branch.
TAG_PATTERNS = [
    re.compile(r'FIREFOX_(?P<major>\d+)_(?P<rest>\d+(?:_\d+)*)_RELEASE'),
    re.compile(r'FIREFOX_(?P<major>\d+)_(?P<rest>\d+(?:_\d+)*)esr_RELEASE'),
    re.compile(r'FIREFOX_RELEASE_(?P<major>\d+)_END'),
    re.compile(r'FIREFOX_(?P<major>\d+)_(?P<rest>0b\d+)_RELEASE'),
    re.compile(r'FIREFOX_BETA_(?P<major>\d+)_END'),
    re.compile(r'FIREFOX_BETA_(?P<major>\d+)_BASE'),
    re.compile(r'FIREFOX_AURORA_(?P<major>\d+)_BASE'),
]

# {Firefox version: {database: schema version}} where the only tag there is predates a
# schema change made later in that version's release cycle. Read from the release
# branches in github.com/mozilla/gecko-dev: GECKO140_2012071314_RELBRANCH and
# GECKO230_2013073013_RELBRANCH. The other versions from 13 to 45 match theirs.
CORRECTIONS = {
    14: {'places.sqlite': 21},
    23: {'places.sqlite': 23},
}

# The oldest version with a tag at or after its own source. 4.0's betas are tagged too,
# but 5 to 12 have nothing.
OLDEST_VERSION = 13


def list_tags():
    """Every tag name in the Firefox repository."""
    out = subprocess.run(['git', 'ls-remote', '--tags', '--refs', REPOSITORY],
                         capture_output=True, text=True, check=True).stdout
    return [line.rsplit('refs/tags/', 1)[-1] for line in out.splitlines()]


def pick_release_tags(tags):
    """{Firefox version: the tag to read it at}, the last one of the best kind it has."""
    best = {}
    for tag in tags:
        for rank, pattern in enumerate(TAG_PATTERNS):
            match = pattern.fullmatch(tag)
            if not match:
                continue
            major = int(match['major'])
            numbers = tuple(int(n) for n in re.findall(r'\d+', match.groupdict().get('rest') or ''))
            candidate = (-rank, numbers, tag)
            if major >= OLDEST_VERSION and candidate > best.get(major, (-len(TAG_PATTERNS),)):
                best[major] = candidate
            break
    return {major: tag for major, (_, _, tag) in sorted(best.items())}


def schema_version_in(source):
    """The schema version constant defined in a source file, or None if there isn't exactly one."""
    values = set(VERSION_RE.findall(re.sub(r'//.*', '', source)))
    return int(values.pop()) if len(values) == 1 else None


def read_schema_version(tag, database):
    """(schema version, path it came from) at a tag, or (None, None)."""
    for path in DATABASES[database]:
        source = chromium_tool.fetch(tag, path, RAW_FILES)
        version = schema_version_in(source) if source is not None else None
        if version is not None:
            return version, path
    return None, None


def collect(release_tags, old):
    """(schema_versions, source_paths, unresolved) for every release tag.

    What 'old' (the last run's data) read at the same tag is kept. unresolved lists the
    (database, Firefox version) pairs no known path had.
    """
    schema_versions = {}
    source_paths = {database: dict(old['SOURCE_PATHS'].get(database, {})) for database in DATABASES}
    jobs, unresolved = [], []
    for major, tag in release_tags.items():
        schema_versions[major] = {}
        for database in DATABASES:
            before = old['SCHEMA_VERSIONS'].get(major, {}).get(database)
            if before is not None and old['RELEASE_TAGS'].get(major) == tag:
                schema_versions[major][database] = before
            else:
                jobs.append((major, tag, database))

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        found = pool.map(lambda job: read_schema_version(job[1], job[2]), jobs)
        for (major, _, database), (version, path) in zip(jobs, found):
            if version is None:
                unresolved.append((database, major))
                continue
            schema_versions[major][database] = version
            first, last = source_paths[database].get(path, (major, major))
            source_paths[database][path] = (min(first, major), max(last, major))
    for major, row in CORRECTIONS.items():
        if major in schema_versions:
            schema_versions[major].update(row)
    return schema_versions, source_paths, unresolved


def render(release_tags, schema_versions, source_paths):
    """The data module's source."""
    lines = [
        '# Generated by tools/update_firefox_schema_versions.py. Do not edit by hand;',
        '# rerun the script to refresh it.',
        '"""The schema version (PRAGMA user_version) each Firefox release writes to its databases.',
        '',
        'Read from the Firefox source at each version\'s last release, or the nearest tag to it.',
        'Firefox.determine_version in firefox.py maps a database\'s number back to the Firefox',
        'versions listed here.',
        '"""',
        '',
        f'GENERATED = {datetime.date.today().isoformat()!r}',
        '',
        '# {Firefox version: the tag its schema versions were read from}',
        'RELEASE_TAGS = {',
    ]
    lines += [f'    {major}: {tag!r},' for major, tag in sorted(release_tags.items())]
    lines += ['}', '', '# {Firefox version: {database: schema version}}', 'SCHEMA_VERSIONS = {']
    for major, row in sorted(schema_versions.items()):
        cells = ', '.join(f'{database!r}: {row[database]}' for database in DATABASES if database in row)
        lines.append(f'    {major}: {{{cells}}},')
    lines += ['}', '', '# {database: {source path: (oldest, newest Firefox version its constant was read from)}}',
              'SOURCE_PATHS = {']
    for database in DATABASES:
        lines.append(f'    {database!r}: {{')
        for path, span in sorted(source_paths.get(database, {}).items(), key=lambda item: item[1]):
            lines.append(f'        {path!r}: {span!r},')
        lines.append('    },')
    lines += ['}', '']
    return '\n'.join(lines)


def describe_changes(old, release_tags, schema_versions):
    """Lines saying which Firefox versions were added or changed."""
    changes = []
    for major, tag in release_tags.items():
        before, after = old['SCHEMA_VERSIONS'].get(major, {}), schema_versions[major]
        if major not in old['RELEASE_TAGS']:
            changes.append(f'  Firefox {major} ({tag}): added {after}')
        elif before != after:
            changes.append(f'  Firefox {major} ({tag}): {before} -> {after}')
        elif old['RELEASE_TAGS'][major] != tag:
            changes.append(f'  Firefox {major}: newer release {tag}, schema versions unchanged')
    return changes


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--check', action='store_true',
                        help="don't write anything; exit 1 if the data is out of date")
    parser.add_argument('--full', action='store_true',
                        help='ignore the existing data and read every release again')
    args = parser.parse_args(argv)

    empty = {'RELEASE_TAGS': {}, 'SCHEMA_VERSIONS': {}, 'SOURCE_PATHS': {}}
    saved = chromium_tool.load_data(DATA_MODULE)
    release_tags = pick_release_tags(list_tags())
    print(f'{len(release_tags)} Firefox versions ({min(release_tags)}-{max(release_tags)})', flush=True)

    schema_versions, source_paths, unresolved = collect(release_tags, empty if args.full else saved)
    changes = describe_changes(saved, release_tags, schema_versions)
    print('\n'.join(changes) if changes else 'No changes.')
    for database, major in unresolved:
        print(f'{database}: no schema version found for Firefox {major}. Its source file has probably moved; '
              f'find the new path and add it to DATABASES in {pathlib.Path(__file__).name}.')

    status = 1 if unresolved else 0
    if args.check:
        return 1 if changes else status
    if changes or args.full:
        DATA_MODULE.write_text(render(release_tags, schema_versions, source_paths), encoding='utf-8')
        print(f'Wrote {DATA_MODULE}')
    return status


if __name__ == '__main__':
    sys.exit(main())
