import datetime
import json
import os
import tempfile
import unittest

from pyhindsight.browsers.chrome import Chrome


class TestAccountCapabilities(unittest.TestCase):
    def test_only_capabilities_chrome_knows_the_account_has(self):
        # Chrome's Tribool: 1 is true, 0 is false, -1 is unknown.
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, 'Preferences'), 'w', encoding='utf-8') as f:
                json.dump({'account_info': [{'email': 'a@example.test', 'accountcapabilities': {
                    'accountcapabilities/haytqlldmfya': 1,       # Show email address in UI
                    'accountcapabilities/guydolldmfya': -1,      # Subject to parental controls
                    'accountcapabilities/guzdslldmfya': 0}}]}, f)  # Opted into parental supervision
            chrome = Chrome(tmp, version=[130], timezone=datetime.timezone.utc, no_copy=True)
            chrome.get_preferences(tmp, 'Preferences')
        values = [p['value'] for group in chrome.preferences for p in group['data']
                  if p['name'] == 'Account Capabilities']
        self.assertEqual(['Show email address in UI; '], values)


if __name__ == '__main__':
    unittest.main()
