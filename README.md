<img src="https://raw.githubusercontent.com/RyanDFIR/hindsight/main/documentation/clearer-in-hindsight.jpg" alt="Browser history is clearer in Hindsight" width="100%"/>

Hindsight
=========

Internet history forensics for Google Chrome/Chromium, Mozilla Firefox and Apple Safari

Hindsight is a free tool for analyzing web artifacts. It started with the browsing history of the Google Chrome web browser, has expanded to support other Chromium-based applications, and now also parses Mozilla Firefox profiles and the browsing history of Apple Safari (macOS and iOS). Hindsight can parse a number of different types of web artifacts, including URLs, download history, cache records, bookmarks, autofill records, saved passwords, preferences, browser extensions, HTTP cookies, and Local Storage records (HTML5 cookies). Once the data is extracted from each file, it is correlated with data from other history files and placed in a timeline.

It has a simple web UI - to start it, run "hindsight_gui.py" (or on Windows, the packaged "hindsight_gui.exe") and visit http://localhost:8080 in a browser:  

<img src="https://raw.githubusercontent.com/RyanDFIR/hindsight/main/documentation/interface-v2.gif"/>

The only field you are required to complete is "Profile Path". This is the location of the browser profile you want to analyze (the default profile paths for different OSes are listed at the bottom of this page). Click "Run" and you'll be taken to the results page in where you can save the results to a spreadsheet (or other formats). 

## Download the prebuilt programs

Prebuilt programs for each release are on the [GitHub releases page](https://github.com/RyanDFIR/hindsight/releases/latest), under "Assets". Pick the file for your system:

| System | Command line | Web interface |
| --- | --- | --- |
| Windows | `hindsight.exe` | `hindsight_gui.exe` |
| Linux (x86_64) | `hindsight-linux-x86_64` | `hindsight_gui-linux-x86_64` |
| macOS (Apple silicon) | `hindsight-macos-arm64` | `hindsight_gui-macos-arm64` |
| macOS (Intel) | `hindsight-macos-x86_64` | `hindsight_gui-macos-x86_64` |

On Linux and macOS, make the file runnable first: `chmod +x hindsight-linux-x86_64` (use the name of the file you downloaded). The macOS programs are unsigned, so Gatekeeper blocks them at first. To clear that, run `xattr -d com.apple.quarantine <file>`.

These do not include the "View SQLite DB in Browser" feature. It needs a clone of this repository; see below.

## Install with pip (Manual Installation)

Hindsight needs Python 3.11 or newer. To install it (both the command line tool and the web interface), do:
```sh
pip install pyhindsight
```

The "View SQLite DB in Browser" feature in the Hindsight web interface is not part of that install. It is only available when running Hindsight from a clone of this repository, and it needs Node.js and npm to build. From the root of the clone, run:
```sh
sh install-js.sh
```

## Command Line

There also is a command line version of Hindsight - hindsight.py or hindsight.exe. After a pip install it is also available as `hindsight`, and the web interface as `hindsight-gui`. The user guide in the documentation folder covers many topics, but the info below should get you started with the command line version:

Example usage:  \> hindsight.py -i "C:\Users\Ryan\AppData\Local\Google\Chrome\User Data\Default" -o test_case

Command Line Options:

| Option         | Description                                             |
| -------------- | ------------------------------------------------------- |
| -i or --input  | Path to a browser profile, or a parent directory to search recursively for profiles |
| -o or --output | Name of the output file (without extension) |
| -f or --format | Output format (default is XLSX, other options are SQLite and JSONL) |
| -c or --cache  | Path to the cache directory; only needed if the directory is outside the given "input" directory. Mac systems are setup this way by default. |
| -b or --browser_type | Force one browser for every profile: Chrome, Edge, Brave, Vivaldi, Firefox, Tor or Safari (case-insensitive; Chromium is an alias for Chrome). Omit to auto-detect each profile. |
| -l or --log	 | Location Hindsight should log to (will append if exists) |
| --log-level | How much detail to write to the log: debug, info (the default), warning or error. Use debug when reporting a bug |
| -h or --help   | Shows these options and the default Chrome data locations |
| -t or --timezone | Display timezone for the timestamps in the output (all formats): an IANA name such as `Asia/Kolkata` or `America/New_York`, or an offset from UTC such as `UTC+05:30` |
| --only or --artifacts | Only parse these artifacts (comma-separated; repeatable) |
| --skip or --exclude | Parse everything except these artifacts (comma-separated; repeatable) |
| --list-artifacts | Print the artifact names accepted by `--only` and `--skip`, then exit |
| --progress | How to show progress: `auto` (the default) shows the live table on a terminal and plain lines when stdout is redirected, piped or in CI; `plain` writes one ASCII line per artifact and plugin as it finishes; `live` always shows the live table; `none` shows no progress |

When the input contains profiles from several browsers, omit `--browser_type` to
let Hindsight detect each profile separately. Use the override only when you intend
to treat every discovered profile as the specified browser.

### Links in the input

Symbolic links and Windows junctions are followed only when they lead to somewhere inside the
input folder (or the `--cache` folder). In a copied or mounted image, any other link would lead to
a file on your own computer. Those are not read: the artifact is reported as failed, and the log
names the link and where it leads. If one file in an artifact's folder is such a link, none of that
artifact is parsed. To include the linked file, use an input folder that contains both.
The input folder itself can be a link.

## Selecting Which Artifacts to Parse

By default, Hindsight parses every artifact it finds. `--only` and `--skip` narrow that
down, which is useful for quick triage and for skipping the cache when it is large and
not relevant to the question at hand.

```
hindsight.py -i <profile> --only history,downloads
hindsight.py -i <profile> --skip cache
hindsight.py -i <profile> --only user-activity --skip sessions
```

Artifact names are browser-neutral: `history` selects Chrome's `History` URL records,
Firefox's `places.sqlite` URL records and Safari's `History.db` visits and deleted-history records, so the same command works on any of them. Names are
case-insensitive, and spaces, underscores, and hyphens are interchangeable
(`local-storage`, `local_storage`, and `"Local Storage"` are the same name).

Group names can be used anywhere an artifact name can, and select everything under them:
`user-activity`, `website-storage`, `browser-extensions`, `configuration`, plus `caches`
(every cache artifact) and `all`. `--only` and `--skip` can be combined, with `--skip`
further narrowing `--only`.

Run `hindsight.py --list-artifacts` for the full list with descriptions and aliases.

An artifact excluded by a filter is reported as `[ skipped ]` during the run and noted in
the log, so a report that omits an artifact stays distinguishable from a profile that
never had it. An unrecognized name is an error rather than being ignored, so a typo can't
quietly produce a report covering the wrong artifacts.

Note that version detection still reads the profile's database schemas, so filtering does
not change the detected browser version.

## Default Profile Paths

The Chrome default profile folder default locations are:
* WinXP:   \[userdir\]\Local Settings\Application Data\Google\Chrome\User Data\Default
* Windows Vista and later: \[userdir\]\AppData\Local\Google\Chrome\User Data\Default
* Linux:   \[userdir\]/.config/google-chrome/Default
* macOS:   \[userdir\]/Library/Application Support/Google/Chrome/Default
* iOS:   \Applications\com.google.chrome.ios\Library\Application Support\Google\Chrome\Default
* Android: /userdata/data/com.android.chrome/app_chrome/Default
* CrOS: \home\user\\<GUID\>

Firefox keeps each profile in its own folder, named with a random prefix (for example `ab12cd34.default-release`). The default locations of those folders are:
* Windows: \[userdir\]\AppData\Roaming\Mozilla\Firefox\Profiles\\<profile\>
* Linux:   \[userdir\]/.mozilla/firefox/\<profile\>
* macOS:   \[userdir\]/Library/Application Support/Firefox/Profiles/\<profile\>

Safari keeps its history in one folder. From Safari, Hindsight currently reads `History.db` and nothing else: its visits, and its records of deleted history (`history_tombstones`, Safari 15 and later). Other Safari files are not parsed yet.

Each record of deleted history is a `history deletion` row. Apple doesn't document these records, and what their `start_time` and `end_time` mark (the period that was deleted, when it was deleted, or both) hasn't been confirmed on real data. The row is placed at `end_time`, which JSONL calls "End Time", not a deletion time; both times and every other stored field are in its Value column, as stored. The default locations of the folder are:
* macOS: \[userdir\]/Library/Safari
* iOS:   /private/var/mobile/Library/Safari (from a file system extraction; Hindsight does not read iTunes/Finder backups)

From Safari 17, each extra Safari profile has its own `History.db` somewhere else, so give Hindsight a folder above all of them, such as the user's home folder:
* macOS: \[userdir\]/Library/Containers/com.apple.Safari/Data/Library/Safari/Profiles/\<UUID\>
* iOS:   /private/var/mobile/Containers/Data/Application/\<GUID\>/Library/Safari/Profiles/\<UUID\>

## Feature Requests

Please [file an issue](https://github.com/RyanDFIR/hindsight/issues/new/choose) if you have an idea for a new feature (or spotted something broken).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for how to set up, run the two test suites, and get
the browser profile corpus the end-to-end tests parse.
