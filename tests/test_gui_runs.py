"""Each run in the web UI is its own: records, log and results never carry over."""

import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import unittest

import bottle

import hindsight_gui
import pyhindsight
from pyhindsight import logging_setup
from tests.test_gui_request_checks import call


class TestRuns(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        template_path = list(bottle.TEMPLATE_PATH)
        self.addCleanup(lambda: bottle.TEMPLATE_PATH.__setitem__(slice(None), template_path))
        bottle.TEMPLATE_PATH.insert(0, os.path.dirname(pyhindsight.__file__))
        # /jsonl writes a temporary file to the working directory.
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.tmp)
        self.addCleanup(self.close_log)
        hindsight_gui.analysis_session = None
        self.addCleanup(setattr, hindsight_gui, 'analysis_session', None)

    @staticmethod
    def close_log():
        if getattr(logging_setup, '_handler', None) is not None:
            logging.getLogger().removeHandler(logging_setup._handler)
            logging_setup._handler.close()
            logging_setup._handler = None

    def case(self, name):
        """A folder with a Chrome profile that has visited one page, named for the case."""
        profile = os.path.join(self.tmp, name, 'Default')
        os.makedirs(profile)
        with sqlite3.connect(os.path.join(profile, 'History')) as con:
            con.executescript('''
                CREATE TABLE meta(key, value);
                CREATE TABLE urls(id, url, title, visit_count, typed_count, last_visit_time, hidden, favicon_id);
                CREATE TABLE visits(id, url, visit_time, from_visit, transition, segment_id, visit_duration);
            ''')
            con.execute("INSERT INTO urls VALUES (1, ?, 't', 1, 0, 13300000000000000, 0, 0)", (f'https://{name}.example/',))
            con.execute('INSERT INTO visits VALUES (1, 1, 13300000000000000, 0, 0, 0, 0)')
        con.close()
        return os.path.dirname(profile)

    def post(self, name, log_path):
        return call('POST', '/run', form={
            'csrf_token': hindsight_gui.CSRF_TOKEN, 'profile_path': self.case(name), 'cache_path': '',
            'browser_type': '', 'timezone': 'UTC', 'log_path': log_path,
            'temp_dir': os.path.join(self.tmp, 'temp'), 'log_level': 'info'})

    def run_case(self, name):
        log_path = os.path.join(self.tmp, f'{name}.log')
        status, _ = self.post(name, log_path)
        self.assertIn(status, (302, 303))  # it depends on the HTTP version
        return log_path

    def exported_urls(self):
        status, body = call('GET', '/jsonl')
        self.assertEqual(200, status)
        return {json.loads(line).get('url') for line in body.splitlines()} - {None}

    def test_a_second_run_without_opening_the_form_again(self):
        # What the Back button does: the form comes from the browser's own copy.
        call('GET', '/')
        first_log = self.run_case('case-a')
        self.assertEqual({'https://case-a.example/'}, self.exported_urls())
        second_log = self.run_case('case-b')
        self.assertEqual({'https://case-b.example/'}, self.exported_urls())
        _, page = call('GET', '/results')
        self.assertIn('case-b', page)
        self.assertNotIn('case-a', page)
        for path, name, other in ((first_log, 'case-a', 'case-b'), (second_log, 'case-b', 'case-a')):
            with self.subTest(log=name), open(path, encoding='utf-8') as f:
                text = f.read()
                self.assertIn(name, text)
                self.assertNotIn(other, text)

    def test_a_page_from_an_earlier_run_cannot_export_the_latest(self):
        def links():
            _, page = call('GET', '/results')
            return re.findall(r"location\.href='(/[a-z-]+\?run=[^']+)'", page)

        self.run_case('case-a')
        first = links()
        self.assertEqual(['/xlsx', '/jsonl', '/sqlite', '/sqlite-view'], [link.split('?')[0] for link in first])
        self.run_case('case-b')
        for link in first + [first[0].replace('/xlsx', '/results')]:
            with self.subTest(link=link):
                status, body = call('GET', link)
                self.assertEqual(409, status)
                self.assertIn('earlier run', body)
                self.assertNotIn('case-b', body)
        for link in links():
            with self.subTest(link=link):
                self.assertEqual(200, call('GET', link)[0])

    def test_a_run_that_cannot_open_its_log_keeps_the_last_results(self):
        self.run_case('case-a')
        run_id = hindsight_gui.run_id
        status, body = self.post('case-b', os.path.join(self.tmp, 'no such folder', 'b.log'))
        self.assertEqual(400, status)
        self.assertIn('Could not open the log file', body)
        self.assertEqual(run_id, hindsight_gui.run_id)
        self.assertEqual({'https://case-a.example/'}, self.exported_urls())

    def test_opening_the_form_keeps_the_results(self):
        # Any web page can make the browser request the form, with an image tag for one.
        self.run_case('case-a')
        self.assertEqual(200, call('GET', '/')[0])
        self.assertEqual({'https://case-a.example/'}, self.exported_urls())

    def test_results_before_any_run_go_to_the_form(self):
        for path in sorted(hindsight_gui.RESULT_PATHS):
            with self.subTest(path=path):
                self.assertIn(call('GET', path)[0], (302, 303))


if __name__ == '__main__':
    unittest.main()
