# Writing a Hindsight plugin

A plugin is one Python file that runs after Hindsight has parsed a profile and before the
report is written. Most plugins look through the parsed records for something they
recognize, such as a cookie with a time in it, and explain it in the record's
Interpretation field. A plugin can also add its own sheet to the XLSX report.

## A complete example

Sites that use the Meta Pixel set a cookie named `_fbp`, with a value like
`fb.1.1705320000000.1234567890`. The third part is when the cookie was made, in
milliseconds since 1970. This plugin decodes it:

```python
import re

friendlyName = "Meta Pixel Cookie Parser"
description = "Decodes the creation time in _fbp cookies"
artifactTypes = ("cookie",)
remoteLookups = 0
browser = "all"
version = "20261222"
parsedItems = 0


def plugin(analysis_session=None):
    from pyhindsight.utils import friendly_date, to_datetime
    if analysis_session is None:
        return

    global parsedItems
    parsedItems = 0
    fbp_re = re.compile(r'^fb\.\d\.(\d{13})\.\d+$')

    for item in analysis_session.parsed_artifacts:
        if not item.row_type.startswith(artifactTypes):
            continue
        if item.name != '_fbp' or item.interpretation is not None:
            continue
        if not isinstance(item.value, str):
            continue
        m = fbp_re.search(item.value)
        if m:
            created = to_datetime(m.group(1), analysis_session.timezone, unit='unix_ms')
            item.interpretation = f'Created {friendly_date(created)} [Meta Pixel Cookie]'
            parsedItems += 1

    return f'{parsedItems} cookies parsed'
```

Save it as `meta_pixel.py` in a plugins folder (see the next section) and run Hindsight as
usual. The plugin appears in the "Running Plugins" list with the text it returned.

[`template.py_`](../pyhindsight/plugins/template.py_) is a shorter starting point. Copy it
and change the extension to `.py`.

## Where to put it

Hindsight looks for custom plugins in two places, in this order:

1. A folder named `plugins` beside the program. Create it if it isn't there.
2. The `pyhindsight/plugins` folder, next to the built-in plugins. This one does not apply
   to the prebuilt programs.

"Beside the program" depends on how you run Hindsight:

| How you run it | Folder |
| --- | --- |
| Prebuilt program | `plugins` beside the downloaded file |
| From a clone | `plugins` in the root of the clone, beside `hindsight.py` |
| Installed with pip | `plugins` in the folder that holds the `hindsight` command (`Scripts` on Windows, `bin` elsewhere) |

A file is skipped if its name starts with `_` or is the same as a built-in plugin's. If both
folders have a file with the same name, the first one is used. A plugin can import a helper
module kept beside it. Import it at the top of the plugin, not inside `plugin()`, where it can
no longer be found. Start the helper's name with `_` so it isn't run as a plugin too, and
don't give two plugins' helpers the same name, or both plugins may get the first one.

Custom plugins are ordinary Python and run with your permissions, so read one before you put
it in either folder. The web interface loads every plugin there when its first page opens,
before you choose which to run. When a custom plugin runs, the log names its full path, unless
`--log-level` is `warning` or `error`.

## What Hindsight expects in the file

`plugin(analysis_session=None)` does the work. It gets the `AnalysisSession` for the run,
changes the records in place, and returns a short text saying what it did.

Hindsight also reads two names from the file: `friendlyName`, the name users see, and
`version`, which by convention is the date of the last change (`YYYYMMDD`). The others in
the example (`description`, `artifactTypes`, `remoteLookups`, `browser`, `parsedItems`) are
conventions the built-in plugins follow. Hindsight does not act on them, so listing a type in
`artifactTypes` does nothing unless your code checks it.

**The web interface calls `plugin()` with no session** when it lists the plugins, to find
out whether each one can run. That is why the argument defaults to `None` and the function
returns early. If your plugin needs a package that might not be installed, import it inside
`plugin()`, above the `None` check. The web interface then shows an error icon in place of
the checkbox, with the reason.

## Finding records

Records are in four lists on the session. Which list a record is in depends on its type:

| List | Holds | Useful fields |
| --- | --- | --- |
| `parsed_artifacts` | The Timeline: URLs, downloads, cookies, cache, autofill, bookmarks and so on | `timestamp`, `url`, `name`, `value` |
| `parsed_storage` | Local and Session Storage, IndexedDB, File System, service workers | `origin`, `key`, `value` |
| `parsed_extension_data` | Data stored by extensions | `extension_id`, `key`, `value` |
| `parsed_sync_data` | Chrome sync data | `key`, `value` |

Every record also has `row_type`, `profile` and `interpretation`. The Type column of the
Timeline and Storage sheets shows the `row_type`, so running Hindsight on a profile is the
quickest way to see the types it has. Many have a detail in parentheses, such as `cookie (created)` and
`cookie (accessed)`, so match them with `startswith`.

Any field can be `None`, for example in a deleted record or when a value could not be
decrypted. Check before searching one: an exception ends your plugin, and it is reported as
failed. What it had already written stays in the report.

## Writing an interpretation

Set `item.interpretation` to text. It goes in the Interpretation column of the XLSX report and
the `interpretation` field of the SQLite and JSONL output. End it with the name of the
decoder in brackets, as in `[Meta Pixel Cookie]`, so a reader can tell where it came from.

The XLSX report does not show interpretations for autofill, bookmark and service worker records.
They are in the SQLite and JSONL output.

Built-in plugins run first, then custom ones: those in the folder beside the program, then
those in `pyhindsight/plugins`, in alphabetical order within each. Skipping records that
already have an interpretation keeps one plugin from erasing another's work, but it also
means a built-in plugin may get there first. The Query String Parser, for one, fills in every
URL that has a query string and nothing better. To add to what is there:

```python
note = 'Seen in the case notes [My Plugin]'
item.interpretation = f'{item.interpretation} | {note}' if item.interpretation else note
```

For times, use `to_datetime` and `friendly_date` from `pyhindsight.utils`. Pass
`analysis_session.timezone` so your times match the Timestamp column; without it they are in
UTC. Pass `unit` (`webkit_us`, `unix_us`, `unix_ms` or `unix_s`) if you know it, or the unit is
guessed from the size of the number. If you aren't sure the value is a time, also pass
`quiet=True` and `none_on_failure=True` and skip a result of `None`; otherwise a number that
can't be converted comes back as 1970 or the year 9999.

## Adding a sheet to the XLSX report

Set an attribute on the session to a dictionary with `presentation` and `data`. The attribute's
name must not be one the session already uses. This plugin counts visits by site:

```python
import collections
import urllib.parse

friendlyName = "Visits by Site"
version = "20261222"


def plugin(analysis_session=None):
    if analysis_session is None:
        return

    counts = collections.Counter()
    for item in analysis_session.parsed_artifacts:
        if item.row_type not in ('url', 'url (archived)') or not isinstance(item.url, str):
            continue
        try:
            site = urllib.parse.urlsplit(item.url).netloc
        except ValueError:
            continue  # not a valid URL
        counts[site] += 1

    analysis_session.visits_by_site = {
        'presentation': {
            'title': 'Visits by Site',
            'version': version,
            'columns': [
                {'display_name': 'Site', 'data_name': 'site', 'display_width': 40},
                {'display_name': 'Visits', 'data_name': 'visits', 'display_width': 10},
            ],
        },
        'data': [{'site': site, 'visits': count} for site, count in counts.most_common()],
    }
    return f'{len(counts)} sites counted'
```

Each row of `data` has a value for every column's `data_name`. The sheet is left out when
`data` is empty. It is only in the XLSX report, not in the SQLite or JSONL output.

## When it doesn't work

| What you see | What to check |
| --- | --- |
| The plugin isn't listed | The folder, the `.py` extension, and that the name doesn't start with `_` or match a built-in plugin |
| `import failed` | The log has the error. The prebuilt programs only include the packages Hindsight uses |
| `failed` | `plugin()` raised an exception. The log has its message |
| It runs but finds nothing | The `row_type`, the list the record is in, and whether it already had an interpretation |
| Your edits have no effect in the web interface | Restart it. Each plugin is loaded once |

## Adding a plugin to Hindsight itself

To offer a plugin for everyone, put it in `pyhindsight/plugins`, add its name to `__all__` in
that folder's `__init__.py`, and add it to `hiddenimports` in both files in `spec/` so the
prebuilt programs include it. Then see [CONTRIBUTING.md](../CONTRIBUTING.md).
