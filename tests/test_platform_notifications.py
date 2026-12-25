import datetime
import tempfile
import unittest
from unittest import mock

from pyhindsight.browsers.chrome import Chrome
from pyhindsight.lib.ccl_chromium_reader import ccl_chromium_notifications as ccl

ORIGIN = 'https://calendar.example/'
TAGGED_ID = f'p#{ORIGIN}#1event-notification'


def make_notification(tag, notification_id, first_click=None):
    return ccl.ChromiumNotification(
        level_db_info=None, origin=ORIGIN, persistent_notification_id=None, notification_id=notification_id,
        title='Standup', body='In 10 minutes', data=None, timestamp=None,
        creation_time=datetime.datetime(2026, 1, 2, 3, 4, 5), closed_reason=None,
        time_until_first_click_millis=first_click, time_until_last_click_millis=None, time_until_close_millis=None,
        tag=tag, image=None, icon=None, badge=None, actions=())


class TestPlatformNotificationIdentity(unittest.TestCase):
    """The tag tells one recurring notification apart from unrelated ones; it and the ID used to be dropped."""

    def _values(self, notification):
        browser = Chrome.__new__(Chrome)
        browser.timezone = datetime.timezone.utc
        browser.parsed_artifacts = []
        with tempfile.TemporaryDirectory() as profile, mock.patch.object(ccl, 'NotificationReader') as reader:
            browser.profile_path = profile
            reader.return_value.__enter__.return_value.read_notifications.return_value = [notification]
            browser.get_platform_notifications(profile, 'Platform Notifications')
        return {artifact.row_type: artifact.value.split('\n') for artifact in browser.parsed_artifacts}

    def test_tag_and_id_are_reported_when_shown_and_clicked(self):
        values = self._values(make_notification('event-notification', TAGGED_ID, first_click=1500))

        self.assertEqual({'notification (shown)', 'notification (clicked)'}, set(values))
        for lines in values.values():
            self.assertIn('Tag: event-notification', lines)
            self.assertIn(f'Notification ID: {TAGGED_ID}', lines)

    def test_a_missing_tag_and_id_add_no_lines(self):
        for missing in (None, ''):
            with self.subTest(missing=missing):
                values = self._values(make_notification(missing, missing))
                self.assertEqual({'notification (shown)': ['Body: In 10 minutes']}, values)


if __name__ == '__main__':
    unittest.main()
