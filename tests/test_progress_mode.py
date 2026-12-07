"""--progress: the live table, one plain line per artifact, or nothing (#339).

The live table is for someone watching a terminal. Piped, redirected or in CI it is not a
log, so "auto" picks plain lines there, which can be grepped and diffed across runs.
"""

import contextlib
import io
import logging
import os
import subprocess
import sys
import shutil
import tempfile
import unittest
from unittest import mock

import rich.console

import pyhindsight.browsers.webbrowser as webbrowser
import pyhindsight.plugins
from pyhindsight.plugins import google_searches
from pyhindsight.analysis import AnalysisSession
from pyhindsight.artifact_filter import ArtifactFilter
from pyhindsight.utils import GuardedStdout
from pyhindsight.browsers.webbrowser import (
    PROGRESS_MODES,
    ParseResult,
    PlainProcessingDisplay,
    PluginDisplay,
    ProcessingDisplay,
    QuietProcessingDisplay,
    WebBrowser,
    resolve_progress_mode,
    write_plain_line,
)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class _Stream(io.StringIO):
    def __init__(self, tty):
        super().__init__()
        self._tty = tty

    def isatty(self):
        return self._tty


class TestResolvingAuto(unittest.TestCase):

    def test_auto_is_the_live_table_on_a_terminal(self):
        self.assertEqual('live', resolve_progress_mode('auto', _Stream(tty=True)))

    def test_auto_is_plain_when_stdout_is_not_a_terminal(self):
        self.assertEqual('plain', resolve_progress_mode('auto', _Stream(tty=False)))
        self.assertEqual('plain', resolve_progress_mode(None, _Stream(tty=False)))

    def test_auto_is_plain_for_a_stream_that_cannot_say(self):
        self.assertEqual('plain', resolve_progress_mode('auto', object()))
        closed = io.StringIO()
        closed.close()
        self.assertEqual('plain', resolve_progress_mode('auto', closed))

    def test_live_can_be_asked_for(self):
        # For a pipe that is shown live, where auto would pick plain lines.
        self.assertIn('live', PROGRESS_MODES)
        self.assertEqual('live', resolve_progress_mode('live', _Stream(tty=False)))

    def test_an_explicit_mode_is_kept(self):
        for mode in ('plain', 'none', 'live'):
            with self.subTest(mode=mode):
                self.assertEqual(mode, resolve_progress_mode(mode, _Stream(tty=True)))


class TestPlainLinesAreAscii(unittest.TestCase):

    def test_anything_else_is_a_backslash_escape(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            write_plain_line('Profile: C:\\Users\\Zoë\\Default ☕')
        self.assertEqual('Profile: C:\\Users\\Zo\\xeb\\Default \\u2615\n', out.getvalue())
        out.getvalue().encode('ascii')  # raises if not ASCII

    def test_control_characters_are_escaped_so_a_record_stays_one_line(self):
        # A POSIX directory name can hold a newline, and a plugin can return one.
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            write_plain_line('Profile: /cases/two\nlines\t\x1b[31m\x7f')
            write_plain_line('Plugin: custom (v1): 2 found\r\n3 skipped')
        self.assertEqual(['Profile: /cases/two\\x0alines\\x09\\x1b[31m\\x7f',
                          'Plugin: custom (v1): 2 found\\x0d\\x0a3 skipped'],
                         out.getvalue().splitlines())


class _BrokenStdout(io.StringIO):
    """stdout after the reader of the pipe has gone, as with `| head`."""

    def __init__(self):
        super().__init__()
        self.writes = 0

    def write(self, text):
        self.writes += 1
        raise BrokenPipeError(32, 'Broken pipe')


class TestAPlainLineThatCannotBeWritten(unittest.TestCase):
    """Losing the progress line must not lose the parsing after it."""

    def test_the_error_is_logged_and_later_lines_are_not_tried(self):
        out = _BrokenStdout()
        with contextlib.redirect_stdout(out), \
                self.assertLogs('pyhindsight', logging.WARNING) as logs:
            write_plain_line('[User Activity] URL records: 61')
            write_plain_line('[User Activity] Download records: 3')
        self.assertEqual(1, out.writes)
        self.assertIn('Could not write progress', logs.output[0])

    def test_every_artifact_is_still_parsed(self):
        browser = _browser('plain')
        driver = browser.processing_display(['User Activity', 'Website Storage'])
        with contextlib.redirect_stdout(_BrokenStdout()), \
                self.assertLogs('pyhindsight', logging.WARNING):
            _run_artifacts(driver)
        self.assertEqual(TestEveryDisplayRecordsTheSameResults().results('none')[0],
                         browser.artifact_results)

    def test_a_later_stdout_that_works_still_gets_its_lines(self):
        # The failure is the broken stream's, not the process's: a library caller whose
        # stdout failed once keeps its progress on the next run.
        with contextlib.redirect_stdout(_BrokenStdout()), \
                self.assertLogs('pyhindsight', logging.WARNING):
            write_plain_line('[User Activity] URL records: 61')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            write_plain_line('[User Activity] URL records: 61')
        self.assertEqual('[User Activity] URL records: 61\n', out.getvalue())

    def test_a_stream_that_cannot_be_hashed_or_weakly_referenced_is_handled(self):
        # Anything a caller assigns to sys.stdout: checking it must never raise, and once
        # it has failed it is not tried again.
        self.addCleanup(getattr(webbrowser, '_failed_unhashable_streams', []).clear)
        for stream_class in (_UnhashableStdout, _SlotsStdout):
            with self.subTest(stream=stream_class.__name__):
                working = stream_class()
                with contextlib.redirect_stdout(working):
                    write_plain_line('[User Activity] URL records: 61')
                self.assertEqual(['[User Activity] URL records: 61\n'], working.written)

                broken = stream_class(broken=True)
                with contextlib.redirect_stdout(broken), \
                        self.assertLogs('pyhindsight', logging.WARNING) as logs:
                    write_plain_line('[User Activity] URL records: 61')
                    write_plain_line('[User Activity] Download records: 3')
                self.assertEqual(1, broken.writes)
                self.assertEqual(1, len(logs.output))


class _UnhashableStdout:
    """A stream that can be weakly referenced but not hashed."""
    __hash__ = None

    def __init__(self, broken=False):
        self.broken = broken
        self.writes = 0
        self.written = []

    def __eq__(self, other):
        return self is other

    def write(self, text):
        self.writes += 1
        if self.broken:
            raise BrokenPipeError(32, 'Broken pipe')
        if self.written and not self.written[-1].endswith('\n'):
            self.written[-1] += text
        else:
            self.written.append(text)
        return len(text)

    def flush(self):
        pass


class _SlotsStdout:
    """A stream that cannot be weakly referenced either: slots, and no base with a
    __weakref__ to inherit."""
    __slots__ = ('broken', 'writes', 'written')
    __hash__ = None
    __init__ = _UnhashableStdout.__init__
    __eq__ = _UnhashableStdout.__eq__
    write = _UnhashableStdout.write
    flush = _UnhashableStdout.flush


class TestGuardedStdout(unittest.TestCase):
    """The command line's stdout: a failed write loses only what it wrote."""

    def test_writes_pass_through_until_one_fails(self):
        out = io.StringIO()
        guarded = GuardedStdout(out)
        print('banner', file=guarded, flush=True)
        self.assertEqual('banner\n', out.getvalue())
        self.assertFalse(guarded.failed)

    def test_after_a_failure_nothing_raises_and_nothing_more_is_tried(self):
        broken = _BrokenStdout()
        guarded = GuardedStdout(broken)
        with self.assertLogs('pyhindsight', logging.WARNING) as logs:
            print('Running Plugins', file=guarded, flush=True)
            print('Writing Output', file=guarded, flush=True)
            rich.console.Console(file=guarded).rule('Writing Output')
        self.assertTrue(guarded.failed)
        self.assertEqual(1, broken.writes)
        self.assertEqual(1, len(logs.output))

    def test_anything_else_is_the_wrapped_stream(self):
        stream = _Stream(tty=True)
        self.assertTrue(GuardedStdout(stream).isatty())


def _browser(mode='live'):
    browser = WebBrowser('fixture-profile', 'Chrome')
    browser.display_version = '999'
    browser.progress_mode = mode
    return browser


def _run_artifacts(driver):
    """One of each outcome the table can show."""
    def raises():
        raise ValueError('bad block')

    def partial():
        driver.browser.parsed_artifacts.append('row')
        return ParseResult(5, unparsed_sources=1, unparsed_records=2)

    def delivers(n):
        def parser():
            driver.browser.parsed_artifacts.extend(['row'] * n)
            return n
        return parser

    with driver:
        driver.group('User Activity')
        driver.run('URL', 'URL', delivers(61), display_value='URL records', artifact='history')
        driver.run('Downloads', 'Downloads', lambda: None, display_value='Download records',
                   artifact='downloads')
        driver.group('Website Storage')
        driver.run('Local Storage', 'Local Storage', partial,
                   display_value='Local Storage records', artifact='local-storage')
        driver.run('Session Storage', 'Session Storage', raises,
                   display_value='Session Storage records', artifact='session-storage')
        driver.run('Cookies', 'Cookies', delivers(3), display_value='Cookie records',
                   artifact='cookies')


class TestPlainProcessingDisplay(unittest.TestCase):

    def run_plain(self, artifact_filter=None):
        browser = _browser('plain')
        if artifact_filter is not None:
            browser.artifact_filter = artifact_filter
        driver = browser.processing_display(['User Activity', 'Website Storage'])
        self.assertIsInstance(driver, PlainProcessingDisplay)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertLogs('pyhindsight', logging.WARNING):
            _run_artifacts(driver)
        return out.getvalue().splitlines(), browser

    def test_one_line_per_artifact_as_it_finishes(self):
        lines, _ = self.run_plain()
        self.assertEqual([
            'Profile: ' + _browser().display_profile_path + ' (Chrome v999)',
            '[User Activity] URL records: 61',
            '[User Activity] Download records: Failed',
            '[Website Storage] Local Storage records: 5 (1 source, 2 records unparsed)',
            '[Website Storage] Session Storage records: Failed',
            '[Website Storage] Cookie records: 3',
        ], lines)

    def test_an_artifact_left_out_by_the_filter_says_skipped(self):
        lines, _ = self.run_plain(ArtifactFilter.from_selectors(None, ['cookies']))
        self.assertEqual('[Website Storage] Cookie records: skipped', lines[-1])

    def test_two_runs_write_the_same_lines(self):
        self.assertEqual(self.run_plain()[0], self.run_plain()[0])


class TestEveryDisplayRecordsTheSameResults(unittest.TestCase):
    """Only the presentation differs: what each artifact produced is recorded the same."""

    def results(self, mode):
        browser = _browser(mode)
        driver = browser.processing_display(['User Activity', 'Website Storage'])
        if isinstance(driver, ProcessingDisplay) and mode == 'live':
            driver.console = rich.console.Console(file=io.StringIO(), width=110)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertLogs('pyhindsight', logging.WARNING):
            _run_artifacts(driver)
        return browser.artifact_results, out.getvalue()

    def test_live_plain_and_none_agree(self):
        live, _ = self.results('live')
        plain, _ = self.results('plain')
        none, printed = self.results('none')
        self.assertEqual(live, plain)
        self.assertEqual(live, none)
        self.assertEqual('', printed)

    def test_each_mode_gets_its_display(self):
        for mode, cls in (('live', ProcessingDisplay), ('plain', PlainProcessingDisplay),
                          ('none', QuietProcessingDisplay)):
            with self.subTest(mode=mode):
                self.assertIs(cls, type(_browser(mode).processing_display(['Group'])))


class TestPluginDisplay(unittest.TestCase):

    def run_plugins(self, mode):
        console = rich.console.Console(file=io.StringIO(), width=110)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), PluginDisplay(mode, console) as display:
            display.started('Google Searches', '20160912')
            display.finished('Google Searches', '20160912', '5 searches parsed')
            display.finished('broken_plugin', 'unknown', 'import failed', failed=True)
            display.started('Time Discrepancy Finder', '20170129')
            display.finished('Time Discrepancy Finder', '20170129', 'failed', failed=True)
        return out.getvalue().splitlines(), display

    def test_plain_writes_one_line_per_plugin(self):
        lines, _ = self.run_plugins('plain')
        self.assertEqual([
            'Plugin: Google Searches (v20160912): 5 searches parsed',
            'Plugin: broken_plugin (vunknown): import failed',
            'Plugin: Time Discrepancy Finder (v20170129): failed',
        ], lines)

    def test_none_writes_nothing(self):
        self.assertEqual([], self.run_plugins('none')[0])

    def test_live_keeps_one_row_per_plugin(self):
        lines, display = self.run_plugins('live')
        self.assertEqual([], lines)  # the table goes to its console, not to print()
        self.assertEqual(['5 searches parsed', 'import failed', 'failed'],
                         [row[2] for row in display.rows])


# Plugins that fail in the ways the plugin loops must report rather than drop or die on.
BROKEN_PLUGINS = {
    # Raises on import, but not ImportError.
    'raises_on_load': "raise RuntimeError('broken on load')\n",
    # Sets no friendlyName or version, and fails when run.
    'unnamed_fails': "def plugin(analysis_session=None):\n    raise ValueError('broken run')\n",
    # Sets no friendlyName or version, and works.
    'unnamed_works': "def plugin(analysis_session=None):\n    return '2 items parsed'\n",
    # Fails on import with ImportError itself.
    'missing_import': "import a_module_no_plugin_will_ever_have\n",
}


def _write_plugins(directory):
    os.makedirs(directory, exist_ok=True)
    for name, source in BROKEN_PLUGINS.items():
        with open(os.path.join(directory, name + '.py'), 'w', encoding='utf-8') as f:
            f.write(source)


class TestPluginsThatBreak(unittest.TestCase):
    """The web interface's plugin loop (AnalysisSession.run_plugins)."""

    def setUp(self):
        self.plugin_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.plugin_dir, ignore_errors=True)
        _write_plugins(self.plugin_dir)
        patcher = mock.patch.object(pyhindsight.plugins, 'custom_plugin_dirs',
                                    return_value=[self.plugin_dir])
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in BROKEN_PLUGINS:
            self.addCleanup(sys.modules.pop, pyhindsight.plugins.CUSTOM_MODULE_PREFIX + name, None)

    def run_plugins(self, selected):
        session = AnalysisSession()
        session.selected_plugins = selected
        session.progress_mode = 'plain'
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            session.run_plugins()
        # Only the progress lines: the "Running Plugins" heading is printed too.
        return [line for line in out.getvalue().splitlines()
                if line.startswith('Plugin: ')], session

    def test_a_custom_plugin_that_raises_on_load_is_shown_as_failed(self):
        lines, session = self.run_plugins(['raises_on_load'])
        self.assertEqual(['Plugin: raises_on_load (vunknown): import failed'], lines)
        # And in the report, as a plugin that fails when run is.
        self.assertEqual(['raises_on_load', 'unknown', 'import failed'],
                         session.plugin_results['raises_on_load'])

    def test_a_custom_plugin_that_cannot_be_imported_is_in_the_report(self):
        # The ImportError branch, beside the one for any other error above.
        lines, session = self.run_plugins(['missing_import'])
        self.assertEqual(['Plugin: missing_import (vunknown): import failed'], lines)
        self.assertEqual(['missing_import', 'unknown', 'import failed'],
                         session.plugin_results['missing_import'])

    def test_a_plugin_without_a_name_or_version_is_reported_not_fatal(self):
        lines, session = self.run_plugins(['unnamed_fails', 'unnamed_works'])
        self.assertEqual(['Plugin: unnamed_fails (vunknown): failed',
                          'Plugin: unnamed_works (vunknown): 2 items parsed'], lines)
        self.assertEqual(['unnamed_fails', 'unknown', 'failed'],
                         session.plugin_results['unnamed_fails'])

    def test_a_built_in_plugin_that_raises_on_load_is_shown_as_failed(self):
        name = pyhindsight.plugins.__all__[0]
        with mock.patch('pyhindsight.analysis.importlib.import_module',
                        side_effect=RuntimeError('broken on load')):
            lines, session = self.run_plugins([name])
        self.assertEqual([f'Plugin: {name} (vunknown): import failed'], lines)
        self.assertEqual([name, 'unknown', 'import failed'], session.plugin_results[name])

    def test_a_built_in_plugin_that_cannot_be_imported_is_in_the_report(self):
        name = pyhindsight.plugins.__all__[0]
        with mock.patch('pyhindsight.analysis.importlib.import_module',
                        side_effect=ImportError('no module')):
            lines, session = self.run_plugins([name])
        self.assertEqual([f'Plugin: {name} (vunknown): import failed'], lines)
        self.assertEqual([name, 'unknown', 'import failed'], session.plugin_results[name])


class TestTheCommandLine(unittest.TestCase):
    """The real CLI, out of process, with stdout a pipe: not a terminal."""

    def run_cli(self, *extra, script=None):
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [sys.executable, script or os.path.join(REPO, 'hindsight.py'),
                 '-i', os.path.join(REPO, 'tests', 'fixtures', 'profiles', '60'),
                 '-o', os.path.join(tmp, 'out'), '-f', 'jsonl',
                 '-l', os.path.join(tmp, 'hindsight.log'),
                 '--temp_dir', os.path.join(tmp, 'temp'), *extra],
                capture_output=True, cwd=REPO, timeout=300)
        self.assertEqual(0, result.returncode, result.stderr.decode(errors='replace'))
        return result.stdout

    def progress_lines(self, stdout):
        return [line for line in stdout.decode('ascii', errors='replace').splitlines()
                if line.startswith(('Profile: ', '[', 'Plugin: '))]

    def test_a_pipe_gets_plain_lines_by_default(self):
        lines = self.progress_lines(self.run_cli())
        self.assertIn('[User Activity] URL records: 61', lines)
        # Read the version from the plugin, so a version bump doesn't break the test.
        self.assertIn(f'Plugin: Google Searches (v{google_searches.version}): 5 searches parsed',
                      lines)

    def test_plain_lines_are_ascii(self):
        stdout = self.run_cli('--progress', 'plain')
        for line in stdout.splitlines():
            if line.startswith((b'Profile: ', b'[', b'Plugin: ')):
                line.decode('ascii')  # raises if not ASCII

    def test_none_writes_no_progress_lines(self):
        self.assertEqual([], self.progress_lines(self.run_cli('--progress', 'none')))

    # Runs hindsight.py with a stdout that takes one write and then fails every one after
    # it, as with `hindsight.py ... | head -1` once head has gone. A real pipe cannot show
    # this reliably: a run this small fits in the pipe's buffer before its reader closes.
    STDOUT_FAILS_AFTER_ONE_WRITE = '''
import io, runpy, sys

class Gone(io.TextIOBase):
    writes = 0
    def isatty(self):
        return False
    def write(self, text):
        Gone.writes += 1
        if Gone.writes > 1:
            raise BrokenPipeError(32, 'Broken pipe')
        return len(text)

sys.stdout = Gone()
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
'''

    def test_the_report_is_written_after_stdout_stops_taking_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, 'hindsight.log')
            result = subprocess.run(
                [sys.executable, '-c', self.STDOUT_FAILS_AFTER_ONE_WRITE,
                 os.path.join(REPO, 'hindsight.py'),
                 '-i', os.path.join(REPO, 'tests', 'fixtures', 'profiles', '60'),
                 '-o', os.path.join(tmp, 'out'), '-f', 'jsonl', '-l', log_path,
                 '--temp_dir', os.path.join(tmp, 'temp'), '--progress', 'plain'],
                capture_output=True, cwd=REPO, timeout=300)
            self.assertEqual(0, result.returncode, result.stderr.decode(errors='replace'))
            self.assertTrue(os.path.getsize(os.path.join(tmp, 'out.jsonl')) > 0)
            with open(log_path, encoding='utf-8', errors='replace') as f:
                log_text = f.read()
            self.assertIn('Could not write to stdout', log_text)
            self.assertIn('Plugins:', log_text)  # the plugins still ran

    def run_cli_over_an_existing_sqlite(self, answer, stdout_fails):
        """Run with -f sqlite over an existing report, answering the overwrite question
        with `answer`. Returns the result and the report's bytes afterwards."""
        with tempfile.TemporaryDirectory() as tmp:
            report = os.path.join(tmp, 'out.sqlite')
            with open(report, 'wb') as f:
                f.write(b'an earlier report')
            prefix = ([sys.executable, '-c', self.STDOUT_FAILS_AFTER_ONE_WRITE]
                      if stdout_fails else [sys.executable])
            result = subprocess.run(
                prefix + [os.path.join(REPO, 'hindsight.py'),
                          '-i', os.path.join(REPO, 'tests', 'fixtures', 'profiles', '60'),
                          '-o', os.path.join(tmp, 'out'), '-f', 'sqlite',
                          '-l', os.path.join(tmp, 'hindsight.log'),
                          '--temp_dir', os.path.join(tmp, 'temp'), '--progress', 'plain'],
                input=answer.encode('ascii'), capture_output=True, cwd=REPO, timeout=300)
            with open(report, 'rb') as f:
                return result, f.read()

    def test_an_overwrite_question_that_could_not_be_shown_deletes_nothing(self):
        # stdout failed earlier in the run, so the operator never saw the question:
        # an "o" on stdin must not delete their report.
        result, report = self.run_cli_over_an_existing_sqlite('o\n', stdout_fails=True)
        self.assertEqual(1, result.returncode)
        self.assertEqual(b'an earlier report', report)
        self.assertIn(b'Nothing was deleted', result.stderr)

    def test_an_overwrite_question_that_was_shown_is_still_answered(self):
        result, report = self.run_cli_over_an_existing_sqlite('o\n', stdout_fails=False)
        self.assertEqual(0, result.returncode, result.stderr.decode(errors='replace'))
        self.assertIn(b'already exists', result.stdout)
        self.assertNotEqual(b'an earlier report', report)  # overwritten, as answered

    def test_an_xlsx_report_that_cannot_be_written_fails_the_run(self):
        # The exit status says the report was not written, whether or not stdout could
        # show the error: automation reads the status, not the screen.
        for stdout_fails in (False, True):
            with self.subTest(stdout_fails=stdout_fails), \
                    tempfile.TemporaryDirectory() as tmp:
                # A folder where the report goes: opening it for writing fails.
                os.mkdir(os.path.join(tmp, 'out.xlsx'))
                prefix = ([sys.executable, '-c', self.STDOUT_FAILS_AFTER_ONE_WRITE]
                          if stdout_fails else [sys.executable])
                result = subprocess.run(
                    prefix + [os.path.join(REPO, 'hindsight.py'),
                              '-i', os.path.join(REPO, 'tests', 'fixtures', 'profiles', '60'),
                              '-o', os.path.join(tmp, 'out'), '-f', 'xlsx',
                              '-l', os.path.join(tmp, 'hindsight.log'),
                              '--temp_dir', os.path.join(tmp, 'temp'), '--progress', 'plain'],
                    capture_output=True, cwd=REPO, timeout=300)
                self.assertEqual(1, result.returncode, result.stderr.decode(errors='replace'))
                self.assertIn(b'the XLSX report was not written', result.stderr)

    def test_plugins_that_break_are_reported_and_the_run_finishes(self):
        # A copy of hindsight.py, so its "plugins" folder beside it can hold the broken
        # plugins without writing into the repository.
        with tempfile.TemporaryDirectory() as program_dir:
            script = os.path.join(program_dir, 'hindsight.py')
            shutil.copy(os.path.join(REPO, 'hindsight.py'), script)
            _write_plugins(os.path.join(program_dir, 'plugins'))
            env_path = os.environ.get('PYTHONPATH')
            os.environ['PYTHONPATH'] = REPO + (os.pathsep + env_path if env_path else '')
            try:
                lines = self.progress_lines(self.run_cli('--progress', 'plain', script=script))
            finally:
                if env_path is None:
                    del os.environ['PYTHONPATH']
                else:
                    os.environ['PYTHONPATH'] = env_path
        self.assertIn('Plugin: raises_on_load (vunknown): import failed', lines)
        self.assertIn('Plugin: unnamed_fails (vunknown): failed', lines)
        self.assertIn('Plugin: unnamed_works (vunknown): 2 items parsed', lines)


if __name__ == '__main__':
    unittest.main()
