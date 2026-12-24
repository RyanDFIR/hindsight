"""The plugin template and the examples in documentation/plugins.md run as written."""

import datetime
import os
import re
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GUIDE = os.path.join(ROOT, 'documentation', 'plugins.md')
TEMPLATE = os.path.join(ROOT, 'pyhindsight', 'plugins', 'template.py_')


def read(path):
    with open(path, encoding='utf-8') as f:
        return f.read()


def load(source):
    module = types.ModuleType('example_plugin')
    exec(source, module.__dict__)
    return module


def guide_plugin(name):
    """The plugin in the guide whose friendlyName is `name`."""
    for block in re.findall(r'^```python\n(.*?)^```', read(GUIDE), re.MULTILINE | re.DOTALL):
        if f'friendlyName = "{name}"' in block:
            return load(block)
    raise AssertionError(f'no "{name}" plugin in {GUIDE}')


def record(row_type, **fields):
    return types.SimpleNamespace(**{'row_type': row_type, 'interpretation': None, 'url': None,
                                    'name': None, 'value': None, **fields})


def session(*artifacts):
    # Two hours ahead of UTC, to show that times are in the report's timezone.
    return types.SimpleNamespace(parsed_artifacts=list(artifacts),
                                 timezone=datetime.timezone(datetime.timedelta(hours=2)))


class TestPluginExamples(unittest.TestCase):

    def test_template(self):
        plugin = load(read(TEMPLATE))
        self.assertIsNone(plugin.plugin())  # how the web interface checks a plugin
        cookie = record('cookie (created)', value='1705320000')
        no_value = record('cookie (created)')
        not_a_time = record('cookie (created)', value='1234567890123')
        self.assertEqual('1 timestamps parsed', plugin.plugin(session(cookie, no_value, not_a_time)))
        self.assertEqual('2024-01-15 14:00:00 [potential timestamp]', cookie.interpretation)
        self.assertIsNone(not_a_time.interpretation)

    def test_cookie_example(self):
        plugin = guide_plugin('Meta Pixel Cookie Parser')
        self.assertIsNone(plugin.plugin())
        cookie = record('cookie (created)', name='_fbp', value='fb.1.1705320000000.1234567890')
        no_value = record('cookie (created)', name='_fbp')
        self.assertEqual('1 cookies parsed', plugin.plugin(session(cookie, no_value)))
        self.assertEqual('Created 2024-01-15 14:00:00.000 [Meta Pixel Cookie]', cookie.interpretation)

    def test_sheet_example(self):
        plugin = guide_plugin('Visits by Site')
        self.assertIsNone(plugin.plugin())
        run = session(record('url', url='https://a.test/1'),
                      record('url (archived)', url='https://a.test/2'),
                      record('url (from favicons)', url='https://a.test/3'),
                      record('url', url='http://['),
                      record('url', url='https://b.test/'), record('url'))
        self.assertEqual('2 sites counted', plugin.plugin(run))
        self.assertEqual([{'site': 'a.test', 'visits': 2}, {'site': 'b.test', 'visits': 1}],
                         run.visits_by_site['data'])


if __name__ == '__main__':
    unittest.main()
