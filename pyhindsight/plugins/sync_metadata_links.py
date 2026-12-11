###################################################################################################
#
# sync_metadata_links.py
#   Names the login, bookmark, visit or URL that a sync metadata row is about
#
###################################################################################################

# Config
friendlyName = 'Sync Metadata Links'
description = 'Names the login, bookmark, visit or URL that a sync metadata row is about'
artifactTypes = ('entity metadata',)
remoteLookups = 0
browser = 'Chrome'
browserVersion = 1
version = '20261210'
parsedItems = 0


def plugin(analysis_session=None):
    """Fill in the Interpretation of "<data type>-md-<storage key>" sync metadata rows.

    The storage key is the record's own key in the same file:

    - passwords: logins.id in Login Data
    - bookmarks: the node id in Bookmarks
    - typed_urls: urls.id in History
    - history: the visit's time in History, in microseconds since 1601 UTC

    Autocomplete rows are left alone, since their key already holds the field name and value.

    Only a record this run parsed, from the same profile and file, is named. A row without one
    is left empty rather than called deleted: the record may have been filtered out with --only
    or --skip, or be one Hindsight writes no row for (a permanent bookmark folder, a URL with
    no visits).
    """
    import datetime
    import os
    import re
    from pyhindsight.browsers.webbrowser import WebBrowser
    from pyhindsight.utils import WEBKIT_EPOCH

    global parsedItems
    parsedItems = 0
    if analysis_session is None:
        return

    key_re = re.compile(r'(?:A-)?(passwords|bookmarks|typed_urls|history)-md-(\d+)')
    microsecond = datetime.timedelta(microseconds=1)

    def titled(url, title):
        return f'{url} "{title}"' if title else f'{url}'

    # {(profile, file, data type, storage key): {description: None}}; a dict keeps the order.
    records = {}

    def add(item, data_type, storage_key, text):
        if storage_key is not None:
            key = (item.profile, item.source_item, data_type, str(storage_key))
            records.setdefault(key, {})[text] = None

    for item in analysis_session.parsed_artifacts:
        # Firefox shares these classes, but not Chrome's sync metadata.
        if item.browser_family != 'Chrome':
            continue
        if isinstance(item, WebBrowser.URLItem):
            text = titled(item.url, item.title)
            add(item, 'typed_urls', item.url_id, f'URL {text}')
            if item.visit_time is not None and item.visit_time.tzinfo is not None:
                add(item, 'history', (item.visit_time - WEBKIT_EPOCH) // microsecond, f'Visit to {text}')
        elif isinstance(item, WebBrowser.LoginItem):
            if item.row_type == 'login (never save)':
                add(item, 'passwords', item.login_id, f'"Never save password" entry for {item.url}')
            elif item.row_type == 'login (saved credentials)':
                add(item, 'passwords', item.login_id, f'Login for {item.url}, username "{item.value}"')
        elif isinstance(item, WebBrowser.BookmarkFolderItem):
            add(item, 'bookmarks', item.bookmark_id, f'Bookmark folder "{item.name}" in "{item.parent_folder}"')
        elif isinstance(item, WebBrowser.BookmarkItem):
            add(item, 'bookmarks', item.bookmark_id, f'Bookmark {titled(item.url, item.name)}')

    # A login with no username has only a password row to name it by. Never the password itself.
    for item in analysis_session.parsed_artifacts:
        if isinstance(item, WebBrowser.LoginItem) and item.row_type == 'login (password)' \
                and item.browser_family == 'Chrome' and item.login_id is not None:
            key = (item.profile, item.source_item, 'passwords', str(item.login_id))
            records.setdefault(key, {f'Login for {item.url}, no username': None})

    for item in analysis_session.parsed_sync_data:
        if item.row_type not in artifactTypes or item.interpretation:
            continue
        match = key_re.fullmatch(item.key or '')
        # An entity marked deleted has no record, and its id may have been used again since.
        if not match or 'is_deleted: true' in (item.value or '').splitlines():
            continue
        found = records.get((item.profile, os.path.basename(item.source_path or ''), *match.groups()))
        if found:
            # Several visits can have the same time, so every one is named.
            item.interpretation = '; '.join(found) + f' [{friendlyName}]'
            parsedItems += 1

    # Description of what the plugin did
    return f'{parsedItems} sync metadata rows linked'
