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
import tempfile
import unittest

import rich.console

from pyhindsight.artifact_filter import ArtifactFilter
from pyhindsight.browsers.webbrowser import (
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


class TestTheCommandLine(unittest.TestCase):
    """The real CLI, out of process, with stdout a pipe: not a terminal."""

    def run_cli(self, *extra):
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [sys.executable, os.path.join(REPO, 'hindsight.py'),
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
        self.assertIn('Plugin: Google Searches (v20160912): 5 searches parsed', lines)

    def test_plain_lines_are_ascii(self):
        stdout = self.run_cli('--progress', 'plain')
        for line in stdout.splitlines():
            if line.startswith((b'Profile: ', b'[', b'Plugin: ')):
                line.decode('ascii')  # raises if not ASCII

    def test_none_writes_no_progress_lines(self):
        self.assertEqual([], self.progress_lines(self.run_cli('--progress', 'none')))


if __name__ == '__main__':
    unittest.main()
