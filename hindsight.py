#!/usr/bin/env python3

"""Hindsight - Internet history forensics for Google Chrome/Chromium.

This script parses the files in the Chrome data folder, runs various plugins
against the data, and then outputs the results in a spreadsheet.
"""

import argparse
import collections
import datetime
import importlib
import logging
import os
import re
import shutil
import sys
import time

import pyhindsight
import pyhindsight.plugins
from pyhindsight.analysis import AnalysisSession
from pyhindsight.artifact_filter import ArtifactFilter, UnknownArtifactError, format_catalog
from pyhindsight.browsers.webbrowser import PROGRESS_MODES, PluginDisplay, resolve_progress_mode
from pyhindsight.logging_setup import DEFAULT_LOG_LEVEL, LOG_LEVELS, configure_logging
from pyhindsight.utils import (default_work_dir, get_rich_banner, guard_stdout,
                               make_stdout_resilient, normalize_profile_path, parse_timezone,
                               stdout_failed)

import rich.align
import rich.console
import rich.table
import rich.text


def timezone_argument(value):
    """argparse type for -t: refuse a timezone that can't be understood.

    Falling back to UTC instead would put every timestamp in the report at the wrong
    hour, with only a line in the console to say so.
    """
    timezone = parse_timezone(value)
    if timezone is None:
        raise argparse.ArgumentTypeError(
            f'can\'t understand timezone "{value}"; use an IANA name such as "Asia/Kolkata" '
            f'or an offset from UTC such as "UTC+05:30"')
    return timezone


def parse_arguments(analysis_session):
    description = f'''
Hindsight v{pyhindsight.__version__} - Internet history forensics for Google Chrome/Chromium.

This script parses the files in the Chrome/Chromium data folder, runs various plugins
   against the data, and then outputs the results in a spreadsheet. '''

    epi = r'''
Example:  C:\hindsight.py -i "C:\Users\Ryan\AppData\Local\Google\Chrome\User Data\Default" -o test_case

The Chrome Profile folder default locations are:
   Vista - 11: <userdir>\AppData\Local\Google\Chrome\\User Data\Default\
        WinXP: <userdir>\Local Settings\Application Data\Google\Chrome
                \User Data\Default\        
        Linux: <userdir>/.config/google-chrome/Default/
        MacOS: <userdir>/Library/Application Support/Google/Chrome/Default/
          iOS: \Applications\com.google.chrome.ios\Library\Application Support
                \Google\Chrome\Default\
  Chromium OS: \home\user\<GUID>\
    '''

    class MyParser(argparse.ArgumentParser):
        def error(self, message):
            sys.stderr.write(f'error: {message}\n')
            self.print_help()
            sys.exit(2)

    parser = MyParser(
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=description,
        epilog=epi)

    parser.add_argument('-i', '--input', required=True,
                        help='Path to the Chrome(ium) profile directory (typically "Default"). If a higher-level '
                             'directory is specified instead, Hindsight will recursively search for profiles.', )
    parser.add_argument('-o', '--output', help='Name of the output file (without extension)')
    parser.add_argument('-b', '--browser_type',
                        help='Force a browser for every profile, overriding auto-detection '
                             '(case-insensitive: Chrome, Edge, Brave, Vivaldi, Firefox, Tor, Safari; '
                             'Chromium maps to Chrome). Omit to auto-detect each profile from its files.',
                        default=None)
    parser.add_argument('-f', '--format', choices=analysis_session.available_output_formats,
                        default=analysis_session.available_output_formats[-1], help='Output format')
    parser.add_argument('-l', '--log', help='Location Hindsight should log to (will append if exists)',
                        default=os.path.join(default_work_dir(), 'hindsight.log'))
    parser.add_argument('--log-level', '--log_level', choices=list(LOG_LEVELS), default=DEFAULT_LOG_LEVEL,
                        help='How much detail to write to the log. "info" (the default) keeps the '
                             "run's options and input listing, the per-artifact counts, the skip and "
                             'failure lines and the "Not Parsed items" summary; "debug" adds the '
                             'per-record detail those totals are made of and the per-directory file '
                             "listings. Only Hindsight's own loggers are set; dependencies stay at "
                             "warning either way.")
    parser.add_argument('-t', '--timezone', default='UTC', type=timezone_argument,
                        help='Display timezone for the timestamps in the output (all formats): an IANA name such as '
                             '"Asia/Kolkata" or "America/New_York", or an offset from UTC such as "UTC+05:30"')
    parser.add_argument('-d', '--decrypt', choices=['mac', 'linux'], default=None,
                        help='Try to decrypt Chrome data from a Linux or Mac system; support for both is currently '
                             'buggy and enabling this may cause problems. Only use "--decrypt linux" on data from a '
                             'Linux system, and only use "--decrypt mac" when running Hindsight on the same Mac the '
                             'Chrome data is from.')
    parser.add_argument('-c', '--cache',
                        help='Path to the cache directory; only needed if the directory is outside the given "input" '
                             'directory. Mac systems are set up this way by default. On a Mac, the default cache '
                             'directory location for Chrome is <userdir>/Library/Caches/Google/Chrome/Default/Cache/')
    parser.add_argument('--only', '--artifacts', action='append', metavar='ARTIFACTS',
                        help='Only parse these artifacts (comma-separated; repeatable). Accepts artifact '
                             'names and group names, for example "--only history,downloads" or '
                             '"--only user-activity". Use --list-artifacts to see every name.')
    parser.add_argument('--skip', '--exclude', action='append', metavar='ARTIFACTS',
                        help='Parse everything except these artifacts (comma-separated; repeatable), for '
                             'example "--skip cache". Can be combined with --only, which it further narrows.')
    parser.add_argument('--list-artifacts', '--list_artifacts', action='store_true',
                        help='Print the artifact names accepted by --only and --skip, then exit.')
    parser.add_argument('--nocopy', '--no_copy', action='store_true',
                        help='Deprecated, and has no effect. SQLite databases are always copied before they are '
                             'opened, as opening one in place can change it, and so are Firefox\'s other profile '
                             'and cache files.')
    parser.add_argument('--temp_dir', default=os.path.join(default_work_dir(), 'hindsight-temp'),
                        help='If files are copied before being opened, use this directory as the copy destination')
    parser.add_argument('--progress', choices=PROGRESS_MODES, default='auto',
                        help='How to show progress while parsing and running plugins. "plain" writes one '
                             'line per artifact and plugin as it finishes, in ASCII, for logs, pipes and '
                             'CI; "none" shows no progress; "live" always shows the live table; "auto" (the '
                             'default) shows the live table on a terminal and plain lines when '
                             'stdout is redirected.')

    # --list-artifacts is informational and shouldn't require -i, so handle it before
    # argparse enforces the required arguments.
    if '--list-artifacts' in sys.argv or '--list_artifacts' in sys.argv:
        print(format_catalog())
        sys.exit(0)

    args = parser.parse_args()

    # Resolve --only/--skip into the filter the run will consult. An unrecognized name
    # is fatal rather than ignored: silently dropping a mistyped '--only' term would
    # produce a confident-looking report covering the wrong artifacts.
    try:
        args.artifact_filter = ArtifactFilter.from_selectors(args.only, args.skip)
    except UnknownArtifactError as e:
        parser.error(str(e))

    # main() searches the input for profiles before the run starts, to show the count,
    # and a path that is missing, is a file, or can't be read raised from os.listdir()
    # as a bare traceback. run() reports the same failure cleanly, but too late.
    try:
        os.listdir(args.input)
    except OSError as e:
        parser.error(f'cannot read the input directory "{args.input}": {e.strerror or e}')

    # A relative path the user typed is relative to where they ran the command, the same
    # as -i and -o. The defaults above are already absolute. These used to be joined to
    # the directory of the exe or script, so `-l case/run.log` looked for a `case`
    # folder beside the program and failed when there was none.
    args.log = os.path.abspath(args.log)
    args.temp_dir = os.path.abspath(args.temp_dir)

    # Disable decryption on Linux unless explicitly enabled and supported
    if args.decrypt == 'linux' and analysis_session.available_decrypts['linux'] == 1:
        analysis_session.available_decrypts['linux'] = 1
    else:
        analysis_session.available_decrypts['linux'] = 0

    # Disable decryption on Mac unless explicitly enabled and supported
    if args.decrypt == 'mac' and analysis_session.available_decrypts['mac'] == 1:
        analysis_session.available_decrypts['mac'] = 1
    else:
        analysis_session.available_decrypts['mac'] = 0

    return args


def main():

    make_stdout_resilient()
    # A stdout that stops taking writes, such as a pipe into `head`, loses only what is
    # printed to it: the run still goes on and writes its report.
    guard_stdout()

    def write_excel(analysis_session):
        import io

        # Set up a StringIO object to save the XLSX content to before saving to disk
        string_buffer = io.BytesIO()

        # Generate the XLSX content using the function in the AnalysisSession and save it to the StringIO object
        analysis_session.generate_excel(string_buffer)

        # Go back to the beginning (be kind, rewind)
        string_buffer.seek(0)

        # Write the StringIO object to a file on disk named what the user specified
        with open(f'{analysis_session.output_name}.{analysis_session.selected_output_format}', 'wb') as file_output:
            shutil.copyfileobj(string_buffer, file_output)

    def refuse_unseen_question(output_file):
        # stdout has stopped taking writes, so the operator cannot have seen the
        # question; an answer read now could delete their report. Keep it and stop.
        message = (f'Database file "{output_file}" already exists, and the question '
                   f'whether to overwrite it could not be shown because stdout is not '
                   f'taking writes. Nothing was deleted. Give another output name with -o, '
                   f'or move the existing file.')
        log.error(message)
        print(message, file=sys.stderr)
        sys.exit(1)

    def write_sqlite(analysis_session, console):
        output_file = analysis_session.output_name + '.sqlite'

        if os.path.exists(output_file):
            if os.path.getsize(output_file) > 0:
                console.print(f'\nDatabase file "{output_file}" already exists.\n')
                if stdout_failed():
                    refuse_unseen_question(output_file)
                user_input = console.input('Would you like to (O)verwrite it, (R)ename output file, or (E)xit? ')
                # An answer only counts if the question was shown: stdout can fail while
                # it is written, and the answer could then delete a report unasked.
                if stdout_failed():
                    refuse_unseen_question(output_file)
                over_re = re.compile(r'(^o$|overwrite)', re.IGNORECASE)
                rename_re = re.compile(r'(^r$|rename)', re.IGNORECASE)
                exit_re = re.compile(r'(^e$|exit)', re.IGNORECASE)
                if re.search(exit_re, user_input):
                    console.print("Exiting... ")
                    sys.exit()
                elif re.search(over_re, user_input):
                    os.remove(output_file)
                    console.print(f'Deleted old "{output_file}"')
                elif re.search(rename_re, user_input):
                    output_file = f"{output_file[:-7]}_1.sqlite"
                    console.print(f"Renaming new output to {output_file}")
                else:
                    console.print("Did not understand response.  Exiting... ")
                    sys.exit()

        analysis_session.generate_sqlite(output_file)

    def write_jsonl(analysis_session):
        output_file = analysis_session.output_name + '.jsonl'
        analysis_session.generate_jsonl(output_file)

    console = rich.console.Console()
    rich_banner = get_rich_banner()
    console.print(rich.align.Align.center(rich_banner))

    # Set up the AnalysisSession object, and transfer the relevant input arguments to it
    analysis_session = AnalysisSession()

    # parse_arguments needs the analysis_session as an input to set things like available decrypts
    args = parse_arguments(analysis_session)

    if args.output:
        analysis_session.output_name = args.output

    if args.cache:
        analysis_session.cache_path = args.cache

    analysis_session.selected_output_format = args.format
    analysis_session.artifact_filter = args.artifact_filter
    analysis_session.browser_type = args.browser_type
    analysis_session.timezone = args.timezone
    analysis_session.no_copy = args.nocopy
    analysis_session.temp_dir = args.temp_dir
    analysis_session.log_path = args.log
    # Resolved once, so the parsers and the plugins below show the same kind of progress.
    progress_mode = resolve_progress_mode(args.progress)
    analysis_session.progress_mode = progress_mode

    # Set up logging. See pyhindsight.logging_setup for why the root logger is left
    # at WARNING and only Hindsight's own loggers carry the requested level.
    configure_logging(analysis_session.log_path, args.log_level, extra_loggers=(__name__,))
    log = logging.getLogger(__name__)
    if args.nocopy:
        log.warning('--nocopy is deprecated and has no effect: SQLite databases are always copied '
                    'before they are opened, as opening one in place can change it, and so are '
                    'Firefox\'s other profile and cache files.')

    # Hindsight version info
    log.info(
        '\n' + '#' * 80 +
        f'\n##    Hindsight v{pyhindsight.__version__} (https://github.com/RyanDFIR/hindsight)     ##\n' +
        '#' * 80)

    # Analysis start time
    start_datetime = datetime.datetime.now()
    start_time = str(start_datetime)[:-3]

    # Print input & output directories
    analysis_session.input_path = args.input
    output_name = f'{analysis_session.output_name}.{analysis_session.selected_output_format}'
    # Find browser profiles early so we can display the count. run() searches
    # again; warn=False keeps the "no profiles found" warning to a single line.
    profile_paths = analysis_session.find_browser_profiles(args.input, warn=False)
    profile_count = len(profile_paths)
    console.rule("Processing", style="green")
    meta_table = rich.table.Table(show_header=False, box=None)
    meta_table.add_column("Item", style="bold", justify="right", no_wrap=True)
    meta_table.add_column("Value", overflow="fold")
    meta_table.add_row("Start time", start_time)
    # Shown as discovery spells it, so it matches the profile paths reported below.
    meta_table.add_row("Input directory", normalize_profile_path(args.input))
    if analysis_session.used_input_path_as_profile:
        # The search found nothing and fell back to the input path itself. Saying
        # "1" here reads as a success right next to the warning that says otherwise.
        meta_table.add_row(
            "Profiles found", "[yellow]0 (parsing the input path as a profile)[/yellow]")
    else:
        meta_table.add_row("Profiles found", str(profile_count))
    if analysis_session.artifact_filter.is_active:
        meta_table.add_row("Artifacts", analysis_session.artifact_filter.describe())
    if args.browser_type:
        meta_table.add_row("Browser type", f"{args.browser_type} (forced via -b)")
    else:
        families = collections.Counter(analysis_session.detected_profile_families.values())
        if families:
            detected = ", ".join(f"{count}× {family}" for family, count in sorted(families.items()))
            meta_table.add_row("Detected", detected)
    console.print(rich.align.Align.center(meta_table))
    console.print()
    run_status = analysis_session.run()
    if not run_status:
        if analysis_session.fatal_error:
            console.print(f"\n Fatal Error '{analysis_session.fatal_error}'", style="bold red")
        sys.exit(1)

    if progress_mode != 'none':
        console.rule("Running Plugins", style="green")
        console.print()
    log.info("Plugins:")
    completed_plugins = []
    # Built-in and custom plugins share one display. The custom ones used to run after
    # the live table had closed, so their rows were never shown.
    with PluginDisplay(progress_mode, console) as display:
        # First run built-in plugins that ship with Hindsight
        log.info(" Built-in Plugins:")
        for plugin in pyhindsight.plugins.__all__:
            # Check to see if we've already run this plugin (likely from a different path)
            if plugin in completed_plugins:
                continue

            log.debug(f" - Loading '{plugin}'")
            try:
                module = importlib.import_module(f'pyhindsight.plugins.{plugin}')
            except ImportError as e:
                log.error(f' - Error: {e}')
                display.finished(plugin, "unknown", "import failed", failed=True)
                continue
            except Exception as e:
                log.error(f' - Exception in {plugin} plugin: {e}')
                display.finished(plugin, "unknown", "import failed", failed=True)
                continue

            friendly_name, version = pyhindsight.plugins.plugin_identity(module, plugin)
            try:
                log.info(f" - Running '{friendly_name}' plugin")
                display.started(friendly_name, version)
                parsed_items = module.plugin(analysis_session)
                display.finished(friendly_name, version, parsed_items)
                log.info(f' - Completed; {parsed_items}')
                completed_plugins.append(plugin)
            except Exception as e:
                display.finished(friendly_name, version, "failed", failed=True)
                log.info(f' - Failed; {e}')

        # Then run any custom user-provided plugins. pyhindsight.plugins.custom_plugin_dirs()
        # says where they are looked for.
        log.info(" Custom Plugins:")

        for plugin, plugin_dir in pyhindsight.plugins.find_custom_plugins():
            # The full path, so the log shows which file ran.
            log.info(f" - Loading custom plugin '{plugin}' from {os.path.join(plugin_dir, plugin + '.py')}")
            try:
                module = pyhindsight.plugins.load_custom_plugin(plugin, plugin_dir)
            except ImportError as e:
                log.error(f' - Error: {e}')
                display.finished(plugin, "unknown", "import failed", failed=True)
                continue
            except Exception as e:
                log.error(f' - Exception in {plugin} plugin: {e}')
                display.finished(plugin, "unknown", "import failed", failed=True)
                continue

            friendly_name, version = pyhindsight.plugins.plugin_identity(module, plugin)
            try:
                log.info(f" - Running '{friendly_name}' plugin")
                display.started(friendly_name, version)
                parsed_items = module.plugin(analysis_session)
                display.finished(friendly_name, version, parsed_items)
                log.info(f' - Completed; {parsed_items}')
                completed_plugins.append(plugin)
            except Exception as e:
                display.finished(friendly_name, version, "failed", failed=True)
                log.info(f' - Failed; {e}')

    # Check if output directory exists; attempt to create if it doesn't
    if os.path.dirname(analysis_session.output_name) != "" \
            and not os.path.exists(os.path.dirname(analysis_session.output_name)):
        os.makedirs(os.path.dirname(analysis_session.output_name))

    # Get desired output type form args.format and call the correct output creation function
    output_file = os.path.abspath(f"{analysis_session.output_name}.{analysis_session.selected_output_format}")

    console.print()
    console.rule("Writing Output", style="green")
    console.print()

    # Whether the report was written, kept apart from whether anything could be shown:
    # with stdout gone, a failed write must still end the run with a failure status.
    output_written = True

    if analysis_session.selected_output_format == 'xlsx':
        log.info("Writing output; XLSX format selected")
        try:
            write_excel(analysis_session)
        except IOError:
            output_written = False
            error_type, value, traceback = sys.exc_info()
            message = f"{value} - is the file open?  If so, please close it and try again."
            console.print(message)
            # stderr too, which the stdout guard does not cover: a pipe that has gone
            # must not hide that the report was not written.
            print(f"Error: the XLSX report was not written: {message}", file=sys.stderr)
            log.error(f"Error writing XLSX file; type: {error_type}, value: {value}, traceback: {traceback}")

    elif args.format == 'jsonl':
        log.info("Writing output; JSONL format selected")
        write_jsonl(analysis_session)

    elif args.format == 'sqlite':
        log.info("Writing output; SQLite format selected")
        write_sqlite(analysis_session, console)

    # Display finish info
    total_items = len(analysis_session.parsed_artifacts) + len(analysis_session.parsed_storage)
    elapsed = datetime.datetime.now() - start_datetime
    elapsed_str = str(elapsed).split('.')[0]  # Remove microseconds
    finish_time = str(datetime.datetime.now())[:-3]

    output_table = rich.table.Table(show_header=False, box=None)
    output_table.add_column("Item", style="bold", justify="right", no_wrap=True)
    output_table.add_column("Value", overflow="fold")
    output_table.add_row("Output path", output_file)
    if not output_written:
        output_table.add_row("Output", rich.text.Text("NOT WRITTEN; see the log", style="bold red"))
    output_table.add_row("Log path", os.path.abspath(analysis_session.log_path))
    output_table.add_row("Format", analysis_session.selected_output_format.upper())
    output_table.add_row("Total items", str(total_items))
    unparsed_summary = analysis_session.describe_unparsed_totals()
    if unparsed_summary:
        # Surfaced next to the total so a partial run is never read as a complete one.
        output_table.add_row("Unparsed", rich.text.Text(unparsed_summary, style="yellow"))
    kg_summary = analysis_session.describe_kg_lookup()
    if kg_summary:
        # The lookup is the run's only contact with a third party; say so where it's seen.
        output_table.add_row("Knowledge Graph", kg_summary)
    output_table.add_row("Elapsed time", elapsed_str)
    output_table.add_row("Finish time", finish_time)
    console.print(rich.align.Align.center(output_table))
    log.info(f'Finish time: {str(datetime.datetime.now())[:-3]}\n\n')
    if not output_written:
        sys.exit(1)


if __name__ == "__main__":
    main()
