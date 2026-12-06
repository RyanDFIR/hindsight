"""What the numbers in Chrome's integer columns mean.

These tables were spread through the parsers, one per decoder. They are here so that
tools/check_chrome_enum_coverage.py can read them and say when Chrome has grown a value
Hindsight doesn't know, which happens every few releases: Chrome 140 added two visit
sources, and the download danger types have gone from 9 to 25 since 2019.

Each table's keys are the numbers as they appear in the file, and its values are what
Hindsight shows for them. CHROMIUM_ENUMS at the bottom says which Chromium enum each one
decodes, which is what the coverage check compares against.
"""

# The low 8 bits of visits.transition in the History database: how Chrome got to the page.
# https://source.chromium.org/chromium/chromium/src/+/main:ui/base/page_transition_types.h
PAGE_TRANSITION_CORE = {
    0: 'link',                 # User got to this page by clicking a link on another page.
    1: 'typed',                # User got this page by typing the URL in the URL bar.  This should not be
                               #  used for cases where the user selected a choice that didn't look at all
                               #  like a URL; see GENERATED below.
                               # We also use this for other 'explicit' navigation actions.
    2: 'auto bookmark',        # User got to this page through a suggestion in the UI, for example
                               #  through the destinations page.
    3: 'auto subframe',        # This is a subframe navigation. This is any content that is automatically
                               #  loaded in a non-toplevel frame. For example, if a page consists of
                               #  several frames containing ads, those ad URLs will have this transition
                               #  type. The user may not even realize the content in these pages is a
                               #  separate frame, so may not care about the URL (see MANUAL below).
    4: 'manual subframe',      # For subframe navigations that are explicitly requested by the user and
                               #  generate new navigation entries in the back/forward list. These are
                               #  probably more important than frames that were automatically loaded in
                               #  the background because the user probably cares about the fact that this
                               #  link was loaded.
    5: 'generated',            # User got to this page by typing in the URL bar and selecting an entry
                               #  that did not look like a URL.  For example, a match might have the URL
                               #  of a Google search result page, but appear like 'Search Google for ...'.
                               #  These are not quite the same as TYPED navigations because the user
                               #  didn't type or see the destination URL.
                               #  See also KEYWORD.
    6: 'auto toplevel',        # Chrome 23+ (START_PAGE before that; see PAGE_TRANSITION_CORE_BEFORE_23).
                               # This is a toplevel navigation. This is any content that is automatically
                               #  loaded in a toplevel frame.  For example, opening a tab to show the ASH
                               #  screen saver, opening the devtools window, opening the NTP after the safe
                               #  browsing warning, opening web-based dialog boxes are examples of
                               #  AUTO_TOPLEVEL navigations.
    7: 'form submit',          # The user filled out values in a form and submitted it. NOTE that in
                               #  some situations submitting a form does not result in this transition
                               #  type. This can happen if the form uses script to submit the contents.
    8: 'reload',               # The user 'reloaded' the page, either by hitting the reload button or by
                               #  hitting enter in the address bar.  NOTE: This is distinct from the
                               #  concept of whether a particular load uses 'reload semantics' (i.e.
                               #  bypasses cached data).  For this reason, lots of code needs to pass
                               #  around the concept of whether a load should be treated as a 'reload'
                               #  separately from their tracking of this transition type, which is mainly
                               #  used for proper scoring for consumers who care about how frequently a
                               #  user typed/visited a particular URL.
                               #  SessionRestore and undo tab close use this transition type too.
    9: 'keyword',              # The url was generated from a replaceable keyword other than the default
                               #  search provider. If the user types a keyword (which also applies to
                               #  tab-to-search) in the omnibox this qualifier is applied to the transition
                               #  type of the generated url. TemplateURLModel then may generate an
                               #  additional visit with a transition type of KEYWORD_GENERATED against the
                               #  url 'http://' + keyword. For example, if you do a tab-to-search against
                               #  wikipedia the generated url has a transition qualifer of KEYWORD, and
                               #  TemplateURLModel generates a visit for 'wikipedia.org' with a transition
                               #  type of KEYWORD_GENERATED.
    10: 'keyword generated'    # Corresponds to a visit generated for a keyword. See description of
                               #  KEYWORD for more details.
}

# Core types that meant something else before Chrome 23, when Chromium renamed START_PAGE
# ("the page was specified in the command line or is the start page") to AUTO_TOPLEVEL.
# utils.decode_page_transition picks between this and PAGE_TRANSITION_CORE by the
# profile's possible Chrome versions.
PAGE_TRANSITION_CORE_BEFORE_23 = {
    6: 'start page'
}

# The first Chrome version where PAGE_TRANSITION_CORE's meaning for those types applies.
PAGE_TRANSITION_CORE_CHANGED_VERSION = 23

# The bits above those, which describe the navigation further. Any number of them can be set.
PAGE_TRANSITION_QUALIFIER = {
    0x00800000: 'Blocked',                # A managed user attempted to visit a URL but was blocked.
    0x01000000: 'Forward or Back',        # User used the Forward or Back button to navigate among browsing
                                          #  history.
    0x02000000: 'From Address Bar',       # User used the address bar to trigger this navigation.
    0x04000000: 'Home Page',              # User is navigating to the home page.
    0x08000000: 'From API',               # The transition originated from an external application; the
                                          #  exact definition of this is embedder dependent.
    0x10000000: 'Navigation Chain Start', # The beginning of a navigation chain.
    0x20000000: 'Navigation Chain End',   # The last transition in a redirect chain.
    0x40000000: 'Client Redirect',        # Redirects caused by JavaScript or a meta refresh tag on the page
    0x80000000: 'Server Redirect'         # Redirects sent from the server by HTTP headers. It might be nice
                                          #  to break this out into 2 types in the future, permanent or
                                          #  temporary, if we can get that information from WebKit.
}

# visit_source.source in the History database: where a visit came from.
# https://source.chromium.org/chromium/chromium/src/+/main:components/history/core/browser/history_types.h
VISIT_SOURCE = {
    0:    'Synced',               # Synchronized from somewhere else.
    1:    'Local',                # User browsed. In my experience, this value isn't written; it will be
                                  # null. See https://cs.chromium.org/chromium/src/components/history/
    None: 'Local',                #  core/browser/visit_database.cc
    2:    'Added by Extension',   # Added by an extension.
    3:    'Firefox (Imported)',
    4:    'IE (Imported)',
    5:    'Safari (Imported)',
    6:    'Added by Browser Agent',   # Chrome 140+: "Added by the GLIC actor" (SOURCE_ACTOR).
    7:    'OS Migration (Imported)'}  # Chrome 140+: SOURCE_OS_MIGRATION_IMPORTED.

# Edge used 6 and 7 for its own imports before Chromium took those numbers in Chrome 140.
# Hindsight has decoded them this way since 2021. Seen only in Edge 84 data, and not
# checked against any Microsoft source. What Edge 140+ writes for these is unverified, so
# Chrome.URLItem.decode_source shows both meanings for Edge 140+.
EDGE_VISIT_SOURCE = {
    6: 'Chrome/Edge (Imported)',
    7: 'EdgeHTML (Imported)'}

# The first Chrome version where Chromium's own meanings for visit sources 6 and 7 apply.
CHROMIUM_VISIT_SOURCE_6_7_VERSION = 140

# downloads.state in the History database. The database has its own numbering, which is not
# the download component's: since Chrome 23, 3 is a bug's leftovers and 4 is interrupted.
# https://source.chromium.org/chromium/chromium/src/+/main:components/history/core/browser/download_constants.h
DOWNLOAD_STATE = {
    # Download is actively progressing.
    0: 'In Progress',

    # Download is completely finished.
    1: 'Complete',

    # Download has been canceled.
    2: 'Canceled',

    # 3 is a bug's leftovers, not a state the database meant to write: removing REMOVING
    # from the enum moved INTERRUPTED from 4 to 3, and the database stored the enum value
    # as it stood, so interrupted downloads were written as 3. Chrome 23 gave the database
    # its own constants (crbug.com/140687) and migrated those rows to 4.
    3: 'Interrupted',

    # This state indicates that the download has been interrupted.
    4: 'Interrupted'
}

# downloads.danger_type in the History database.
# https://source.chromium.org/chromium/chromium/src/+/main:components/history/core/browser/download_constants.h
DOWNLOAD_DANGER_TYPE = {
    # The download is safe.
    0: 'Not Dangerous',

    # A dangerous file to the system (eg: a pdf or extension from places
    # other than gallery).
    1: 'Dangerous',

    # Safe Browsing download service shows this URL leads to malicious
    # file download.
    2: 'Dangerous URL',

    # SafeBrowsing download service shows this file content as being
    # malicious.
    3: 'Dangerous Content',

    # The content of this download may be malicious (eg: extension is
    # exe but Safe Browsing has not finished checking the content).
    4: 'Content May Be Malicious',

    # Safe Browsing download service checked the contents of the
    # download, but didn't have enough data to determine whether
    # it was malicious.
    5: 'Uncommon Content',

    # The download was evaluated to be one of the other types of danger,
    # but the user told us to go ahead anyway.
    6: 'Dangerous But User Validated',

    # Safe Browsing download service checked the contents of the
    # download and didn't have data on this specific file,
    # but the file was served from a host known to serve mostly malicious content.
    7: 'Dangerous Host',

    # Applications and extensions that modify browser and/or computer
    # settings.
    8: 'Potentially Unwanted',

    # Download URL allowed by enterprise policy.
    9: 'Allowlisted by Policy',

    # Download is pending a more detailed verdict.
    10: 'Pending Scan',

    # Download is password protected, and should be blocked according
    # to policy.
    11: 'Blocked - Password Protected',

    # Download is too large, and should be blocked according to policy.
    12: 'Blocked - Too Large',

    # Download deep scanning identified sensitive content, and
    # recommended warning the user.
    13: 'Warning - Sensitive Content',

    # Download deep scanning identified sensitive content, and
    # recommended blocking the file.
    14: 'Blocked - Sensitive Content',

    # Download deep scanning identified no problems.
    15: 'Safe - Deep Scanned',

    # Download deep scanning identified a problem, but the file has
    # already been opened by the user.
    16: 'Dangerous, but user opened',

    # The user is enrolled in the Advanced Protection Program, and
    # the server has recommended this file be deep scanned.
    17: 'Prompt for Scanning',

    # Deprecated: The download has a file type that is unsupported for
    # deep scanning, and should be blocked according to policy.
    18: 'Blocked - Unsupported Type',

    # SafeBrowsing download service has classified this file as
    # being associated with account compromise through stealing cookies.
    19: 'Dangerous - Account Compromise',

    # The user has chosen to deep scan this file, but the scan has
    # failed. The safety of this download is unknown.
    20: 'Deep Scan Failed',

    # The server has recommended this encrypted archive prompt the user
    # for a password to use locally for further scanning.
    21: 'Encrypted - Prompt User for Password for Local Scanning',

    # Download is pending a more detailed verdict after a prompt to use
    # the password locally for further scanning.
    22: 'Encrypted - Pending Detailed Verdict after Local Scanning',

    # Download scan is unsuccessful, and should be blocked according to
    # the policy.
    23: 'Blocked - Scan Failed',

    # Download deep scanning identified sensitive content, will force
    # download to GDrive if safe browsing extension is installed.
    24: 'Forced Save to Google Drive',

    # Download deep scanning identified sensitive content, will force
    # download to OneDrive if safe browsing extension is installed.
    25: 'Forced Save to OneDrive'
}

# downloads.interrupt_reason in the History database.
# https://source.chromium.org/chromium/chromium/src/+/main:components/download/public/common/download_interrupt_reason_values.h
DOWNLOAD_INTERRUPT_REASON = {
    # Success
    0:  'No Interrupt',
    # from download_interrupt_reason_values.h on Chromium site
    # File errors

    # Generic file operation failure.
    1:  'File Error',

    # The file cannot be accessed due to security restrictions.
    2:  'Access Denied',

    # There is not enough room on the drive.
    3:  'Disk Full',

    # The directory or file name is too long.
    5:  'Path Too Long',

    # The file is too large for the file system to handle.
    6:  'File Too Large',

    # The file contains a virus.
    7:  'Virus',

    # The file was in use. Too many files are opened at once. We have run out of memory.
    10: 'Temporary Problem',

    # The file was blocked due to local policy.
    11: 'Blocked',

    # An attempt to check the safety of the download failed due to unexpected reasons.
    # See http://crbug.com/153212.
    12: 'Security Check Failed',

    # An attempt was made to seek past the end of a file in opening a
    # file (as part of resuming a previously interrupted download).
    13: 'Resume Error',

    # The partial file didn't match the expected hash.
    14: 'File Hash Mismatch',

    # The source and the target of the download were the same.
    15: 'File Same as Source',

    # Network errors
    # Generic network failure.
    20: 'Network Error',

    # The network operation timed out.
    21: 'Operation Timed Out',

    # The network connection has been lost.
    22: 'Connection Lost',

    # The server has gone down.
    23: 'Server Down',

    # The network request was invalid. This may be due to the original
    # URL or a redirected URL having an unsupported scheme, being an
    # invalid URL, or being disallowed by policy.
    24: 'Invalid Request',

    # Server responses
    # The server indicates that the operation has failed (generic).
    30: 'Server Error',

    # The server does not support range requests.
    31: 'Range Request Error',

    # Obsolete. The download request does not meet the specified precondition.
    # Internal use only: the file has changed on the server.
    32: 'Server Precondition Error',

    # The server does not have the requested data.
    33: 'Unable to get file',

    # Server didn't authorize access to resource.
    34: 'Server Unauthorized',

    # Server certificate problem.
    35: 'Server Certificate Problem',

    # Server access forbidden.
    36: 'Server Access Forbidden',

    # Unexpected server response. This might indicate that the responding
    # server may not be the intended server.
    37: 'Server Unreachable',

    # The server sent fewer bytes than the content-length header. It may
    # indicate that the connection was closed prematurely, or the
    # Content-Length header was invalid. The download is only
    # interrupted if strong validators are present. Otherwise, it is
    # treated as finished.
    38: 'Content Length Mismatch',

    # An unexpected cross-origin redirect happened.
    39: 'Cross Origin Redirect',

    # User input
    # The user canceled the download.
    40: 'Canceled',

    # The user shut down the browser.
    41: 'Browser Shutdown',

    # Crash
    # The browser crashed.
    50: 'Browser Crashed',

    # Local download blocked. For enterprise use; the download will be
    # redirected to cloud storage.
    51: 'Local Download Blocked'
}

# The Chromium enum behind each table, for tools/check_chrome_enum_coverage.py. The names
# are the ones in hindsig.ht's Chrome database data, which reads them from the Chromium
# source at every release.
#
# Chrome's page transition is one enum holding both the core value and the qualifier bits,
# so the two tables are compared together.
CHROMIUM_ENUMS = {
    'PageTransition': {**PAGE_TRANSITION_CORE, **PAGE_TRANSITION_QUALIFIER},
    'VisitSource': VISIT_SOURCE,
    'DownloadState': DOWNLOAD_STATE,
    'DownloadDangerType': DOWNLOAD_DANGER_TYPE,
    'DownloadInterruptReason': DOWNLOAD_INTERRUPT_REASON,
}
