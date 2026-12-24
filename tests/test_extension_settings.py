"""Extension settings are in Secure Preferences or, in older Chromes, in Preferences."""

import datetime
import json
import os
import tempfile
import unittest

from pyhindsight.analysis import HindsightEncoder
from pyhindsight.browsers.chrome import Chrome

UTC = datetime.timezone.utc
A, B, C = 'a' * 32, 'b' * 32, 'c' * 32


def entry(name, **more):
    return {'install_time': '13025854047000000', 'location': 1, 'state': 1, 'path': 'x',
            'granted_permissions': {'api': ['tabs']}, 'manifest': {'name': name, 'version': '1.2'}, **more}


class TestExtensionSettings(unittest.TestCase):
    def parse(self, **files):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, settings in files.items():
            with open(os.path.join(tmp.name, name.replace('_', ' ')), 'w', encoding='utf-8') as f:
                json.dump({'extensions': {'settings': settings}}, f)
        self.chrome = Chrome(tmp.name, version=[30], timezone=UTC, no_copy=True, temp_dir=os.path.join(tmp.name, 'temp'))
        self.chrome.parse_profile()
        return {e.ext_id: e for e in self.chrome.installed_extensions.get('data', [])}

    def events(self):
        return [(r.row_type, r.url, r.source_item) for r in self.chrome.parsed_artifacts if r.row_type.startswith('extension (')]

    def test_settings_in_preferences(self):
        found = self.parse(Preferences={A: entry('Example')})[A]
        self.assertEqual(('Example', '1.2', 'Enabled', ['tabs'], 'Preferences only'),
                         (found.name, found.version, found.state, found.granted_api, found.source))
        self.assertEqual(2013, found.install_time.year)
        self.assertEqual([('extension (installed or updated)', A, 'Preferences')], self.events())

    def test_secure_preferences_is_used_for_an_extension_in_both(self):
        found = self.parse(Preferences={A: entry('Old', state=0), B: entry('Other')}, Secure_Preferences={A: entry('New')})
        self.assertEqual(('New', 'Enabled', 'Secure Prefs + Preferences'), (found[A].name, found[A].state, found[A].source))
        self.assertEqual('Preferences only', found[B].source)
        self.assertCountEqual([('extension (installed or updated)', A, 'Secure Preferences'),
                               ('extension (installed or updated)', B, 'Preferences')], self.events())

    def test_what_the_install_time_is(self):
        # Chrome set install_time again on every update. Later versions keep both times apart.
        new = entry('New', first_install_time='13025854047000000', last_update_time='13025854048000000')
        del new['install_time']
        found = self.parse(Secure_Preferences={A: entry('Old'), B: new})
        self.assertEqual(('installed or updated', 'installed'),
                         (found[A].install_time_event, found[B].install_time_event))
        self.assertCountEqual(
            [('extension (installed or updated)', A), ('extension (installed)', B), ('extension (updated)', B)],
            [(row_type, url) for row_type, url, _ in self.events()])
        jsonl = {r.row_type: json.loads(json.dumps(r, cls=HindsightEncoder)) for r in self.chrome.parsed_artifacts}
        self.assertEqual(
            {'extension (installed)': 'Installation Time', 'extension (updated)': 'Update Time',
             'extension (installed or updated)': 'Installation or Update Time'},
            {row_type: item['timestamp_desc'] for row_type, item in jsonl.items()})
        self.assertEqual(f'Extension installed: New [{B}]: Install source: Internal (Web Store) | Granted host scope: none',
                         jsonl['extension (installed)']['message'])

    def test_granted_hosts_are_only_called_none_when_that_is_known(self):
        unknown = entry('Unknown')
        del unknown['granted_permissions']
        self.parse(Preferences={A: unknown, B: entry('None')})
        values = {r.url: r.value for r in self.chrome.parsed_artifacts}
        self.assertNotIn('host scope', values[A])
        self.assertIn('Granted host scope: none', values[B])

    def test_entries_for_extensions_that_were_never_installed(self):
        with self.assertLogs('pyhindsight', 'INFO') as logs:
            found = self.parse(Preferences={
                A: {'blacklist': True}, B: {'active_permissions': {}, 'disable_reasons': 1, 'state': 0}, C: entry('Real')})
        self.assertEqual([C], list(found))
        self.assertIn('Skipped 2 entries', ''.join(logs.output))

    def test_a_damaged_secure_preferences_does_not_cost_the_other(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, 'Secure Preferences'), 'w') as f:
                f.write('{not json')
            with open(os.path.join(tmp, 'Preferences'), 'w') as f:
                json.dump({'extensions': {'settings': {A: entry('Example')}}}, f)
            chrome = Chrome(tmp, version=[30], timezone=UTC, no_copy=True, temp_dir=os.path.join(tmp, 'temp'))
            chrome.parse_profile()
            self.assertEqual(['Example'], [e.name for e in chrome.installed_extensions['data']])

    def test_source_names(self):
        ext = Chrome.BrowserExtension('p', A, 'n', 'd', '1', None, '{}')
        for on_disk, secure, preferences, expected in (
                (0, 0, 0, 'Unknown'), (1, 0, 0, 'Disk only'), (0, 1, 0, 'Secure Prefs only'), (0, 0, 1, 'Preferences only'),
                (1, 1, 0, 'Disk + Secure Prefs'), (1, 0, 1, 'Disk + Preferences')):
            with self.subTest(expected=expected):
                ext.on_disk, ext.in_secure_prefs, ext.in_preferences = on_disk, secure, preferences
                self.assertEqual(expected, ext.source)


if __name__ == '__main__':
    unittest.main()
