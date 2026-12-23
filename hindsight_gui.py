#!/usr/bin/env python3

import hmac
import os
import secrets
import sys
import logging
import warnings
import bottle
import importlib
import pyhindsight
import pyhindsight.plugins
from pyhindsight.analysis import AnalysisSession
from pyhindsight.logging_setup import DEFAULT_LOG_LEVEL, configure_logging
from pyhindsight.utils import default_work_dir, get_rich_banner, make_stdout_resilient
import rich.align
import rich.console

# The AnalysisSession of the latest run, which the results pages show and export. Each run
# makes its own (see do_run), so one run's records never end up in another's report.
analysis_session = None
# Identifies that run in the results pages' links. A page left open from an earlier run has
# another, so its Save buttons are refused rather than exporting this one. See check_request.
run_id = None
STATIC_PATH = 'static'

HOST = 'localhost'
PORT = 8080

# The names a browser on this machine can reach the server by. Binding to loopback
# keeps other machines out, but not the pages open in the operator's own browser:
# any of them can send requests to localhost. See request_rejection().
ALLOWED_HOSTS = frozenset(f'{name}:{PORT}' for name in ('localhost', '127.0.0.1', '[::1]'))
ALLOWED_ORIGINS = frozenset(f'http://{host}' for host in ALLOWED_HOSTS)

# Sent in the run form and required back on /run. New for every launch, and a page on
# another origin has no way to read it.
CSRF_TOKEN = secrets.token_urlsafe(32)


# The pages that need a run to have been made.
RESULT_PATHS = frozenset(('/error', '/results', '/sqlite', '/xlsx', '/jsonl', '/sqlite-view'))


def request_rejection(method, host, origin=None, token=None):
    """Why a request should be refused, or None if it may go ahead.

    Host is checked on every request. A DNS rebinding page points its own hostname at
    127.0.0.1, which makes it same-origin with this server and lets it read the
    results, but its requests still carry that hostname in Host.

    A POST also needs the form token, and an Origin of ours if the browser sent one.
    Without those, any site could submit the run form blind, choosing the input,
    log and temp paths.
    """
    if (host or '').lower() not in ALLOWED_HOSTS:
        return 'unexpected Host header'
    if method not in ('GET', 'HEAD'):
        if origin is not None and origin.lower() not in ALLOWED_ORIGINS:
            return 'request came from another origin'
        if not hmac.compare_digest((token or '').encode(), CSRF_TOKEN.encode()):
            return 'missing or wrong form token'
    return None


@bottle.hook('before_request')
def check_request():
    request = bottle.request
    token = request.forms.get('csrf_token') if request.method == 'POST' else None
    reason = request_rejection(
        request.method, request.get_header('Host'), request.get_header('Origin'), token)
    if reason:
        bottle.abort(403, f'Request refused: {reason}.')
    if request.path in RESULT_PATHS:
        if analysis_session is None:
            # Nothing has been run yet, for example after a restart with an old tab open.
            bottle.redirect('/')
        if request.query.get('run', run_id) != run_id:
            bottle.abort(409, 'That page is from an earlier run, and Hindsight only keeps the results of '
                              'the latest one. Run the earlier input again to see or save its results.')


def get_plugins_info():

    plugin_descriptions = []
    completed_plugins = []

    # First run built-in plugins that ship with Hindsight
    # log.info(" Built-in Plugins:")
    for plugin in pyhindsight.plugins.__all__:
        # Check to see if we've already run this plugin (likely from a different path)
        if plugin in completed_plugins:
            continue

        description = {'file_name': plugin, 'friendly_name': None, 'version': None, 'error': None,
                       'error_msg': None, 'parent_path': None}

        try:
            module = importlib.import_module("pyhindsight.plugins.{}".format(plugin))
            description['friendly_name'] = module.friendlyName
            description['version'] = module.version
            try:
                module.plugin()
            except ImportError as e:
                description['error'] = 'import'
                description['error_msg'] = e
                continue

        except Exception as e:
            description['error'] = 'other'
            description['error_msg'] = e
            continue

        finally:
            plugin_descriptions.append(description)
            completed_plugins.append(plugin)

    # Then the custom plugins. pyhindsight.plugins.custom_plugin_dirs() says where they
    # are looked for.
    for plugin, plugin_dir in pyhindsight.plugins.find_custom_plugins():
        # file_name is what the form sends back as the selection, and run_plugins()
        # matches it against the plugin's name, so it has no ".py" on it.
        description = {'file_name': plugin, 'friendly_name': None, 'version': None, 'error': None,
                       'error_msg': None, 'parent_path': plugin_dir}

        try:
            module = pyhindsight.plugins.load_custom_plugin(plugin, plugin_dir)
            description['friendly_name'] = module.friendlyName
            description['version'] = module.version
            try:
                module.plugin()
            except ImportError as e:
                description['error'] = 'import'
                description['error_msg'] = e
                continue

        except Exception as e:
            description['error'] = 'other'
            description['error_msg'] = e
            continue

        finally:
            plugin_descriptions.append(description)
            completed_plugins.append(plugin)
    return plugin_descriptions


# Static Routes
@bottle.get(r'/static/<filename:re:.*\.(png|css|ico|svg|json|eot|svg|ttf|woff|woff2|js)>')
def images(filename):
    return bottle.static_file(filename, root=STATIC_PATH)


@bottle.route('/')
def main_screen():

    # Only for the form's choices. Any page can make the browser request this one, so it
    # must not touch the latest run's results.
    form_options = AnalysisSession().__dict__
    return bottle.template(
        os.path.join('templates', 'run.tpl'), form_options, plugins_info=get_plugins_info(),
        csrf_token=CSRF_TOKEN)


@bottle.route('/run', method='POST')
def do_run():
    # A new session here, not in main_screen: the browser's Back button shows the form again
    # without asking for it, so a second run could otherwise add to the first one's records.
    session = AnalysisSession()

    # Get user selections from the UI
    ui_selected_decrypts = bottle.request.forms.getall('selected_decrypts')
    session.selected_plugins = bottle.request.forms.getall('selected_plugins')
    session.input_path = bottle.request.forms.get('profile_path')  # TODO: refactor bottle name
    session.cache_path = bottle.request.forms.get('cache_path')
    # Empty value = "Auto-detect" (per-profile detection); anything else forces an override.
    browser_type = bottle.request.forms.get('browser_type')
    session.browser_type = browser_type if browser_type else None
    session.timezone = bottle.request.forms.get('timezone')
    # A relative path in the form is taken from beside the exe when packaged, and from
    # the directory the server was started in otherwise. See default_work_dir().
    base_dir = default_work_dir()

    log_path = bottle.request.forms.get('log_path')
    if not os.path.isabs(log_path):
        log_path = os.path.join(base_dir, log_path)
    session.log_path = log_path

    # SQLite databases are always copied before opening; see utils.open_sqlite_db.
    session.no_copy = False

    temp_dir = bottle.request.forms.get('temp_dir', 'hindsight-temp')
    if not os.path.isabs(temp_dir):
        temp_dir = os.path.join(base_dir, temp_dir)
    session.temp_dir = temp_dir

    # Set up logging. Shared with the CLI so the two cannot drift; see
    # pyhindsight.logging_setup.
    log_level = bottle.request.forms.get('log_level', DEFAULT_LOG_LEVEL)
    try:
        configure_logging(session.log_path, log_level, extra_loggers=(__name__,))
    except OSError as e:
        bottle.abort(400, f'Could not open the log file: {e}. Nothing was run.')

    # Only now, so that a run which can't start leaves the last one's results in place.
    global analysis_session, run_id
    analysis_session, run_id = session, secrets.token_urlsafe(8)

    log = logging.getLogger(__name__)
    # Suppress ResourceWarning spam from long-running GUI sessions.
    warnings.filterwarnings("ignore", category=ResourceWarning)

    # Hindsight version info
    log.info(
        '\n' + '#' * 80 + '\n###  Hindsight v{} (https://github.com/RyanDFIR/hindsight)  ###\n'
        .format(pyhindsight.__version__) + '#' * 80)

    if 'windows' in ui_selected_decrypts:
        session.available_decrypts['windows'] = 1
    else:
        session.available_decrypts['windows'] = 0

    if 'mac' in ui_selected_decrypts:
        session.available_decrypts['mac'] = 1
    else:
        session.available_decrypts['mac'] = 0

    if 'linux' in ui_selected_decrypts:
        session.available_decrypts['linux'] = 1
    else:
        session.available_decrypts['linux'] = 0

    run_status = session.run()
    if run_status:
        session.run_plugins()
    else:
        print("error :(")
        return bottle.redirect(f'/error?run={run_id}')
    return bottle.redirect(f'/results?run={run_id}')


@bottle.route('/error')
def display_error():
    return bottle.template('templates/error.tpl', analysis_session.__dict__)


@bottle.route('/results')
def display_results():
    return bottle.template('templates/results.tpl', {
        'run_id': run_id,
        'js_installed': os.path.exists(
            os.path.join(STATIC_PATH, 'web_modules/sqlite-view.js')),
        # These are derived from artifact_results rather than stored, so they are
        # properties and don't appear in __dict__. The artifacts table needs all of
        # them -- the status ones so an artifact that couldn't be parsed shows as
        # "failed" rather than as a count of 0.
        'artifacts_counts': analysis_session.artifacts_counts,
        'artifacts_display': analysis_session.artifacts_display,
        'artifacts_status': analysis_session.artifacts_status,
        'artifact_status_summary': analysis_session.artifact_status_summary(),
        'artifact_status_descriptions': analysis_session.artifact_status_descriptions(),
        **analysis_session.__dict__
        })


@bottle.route('/sqlite')
def generate_sqlite():
    temp_output = '.tempdb'
    try:
        os.remove(temp_output)
    except:
        # temp file deletion failed
        pass

    import io
    str_io = io.BytesIO()
    analysis_session.generate_sqlite(temp_output)

    with open(temp_output, 'rb') as f:
        str_io.write(f.read())

    try:
        os.remove(temp_output)
    except:
        # temp file deletion failed
        pass

    bottle.response.headers['Content-Type'] = 'application/x-sqlite3'
    bottle.response.headers['Content-Disposition'] = 'attachment; filename={}.sqlite'.format(analysis_session.output_name)
    str_io.seek(0)
    return str_io.read()


@bottle.route('/xlsx')
def generate_xlsx():
    import io
    string_buffer = io.BytesIO()
    analysis_session.generate_excel(string_buffer)
    string_buffer.seek(0)

    bottle.response.headers['Content-Type'] = \
        'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet; charset=UTF-8'
    bottle.response.headers['Content-Disposition'] = f'attachment; filename="{analysis_session.output_name}.xlsx"'
    return string_buffer


@bottle.route('/jsonl')
def generate_jsonl():
    # TODO: there has to be a way to do this without making a temp file...
    temp_output = '.tempjsonl'
    try:
        os.remove(temp_output)
    except:
        # temp file deletion failed
        pass

    analysis_session.generate_jsonl(temp_output)
    import io
    string_buffer = io.BytesIO()

    with open(temp_output, 'rb') as f:
        string_buffer.write(f.read())

    try:
        os.remove(temp_output)
    except:
        # temp file deletion failed
        pass

    bottle.response.headers['Content-Type'] = 'application/json; charset=UTF-8'
    bottle.response.headers['Content-Disposition'] = f'attachment; filename={analysis_session.output_name}.jsonl'
    string_buffer.seek(0)
    return string_buffer


@bottle.route('/sqlite-view')
def sqlite_view():
    return bottle.template(
        'templates/sqlite_view.tpl', analysis_session.__dict__, run_id=run_id)


def main():
    make_stdout_resilient()
    console = rich.console.Console()
    console.print(rich.align.Align.center(get_rich_banner()))
    global STATIC_PATH

    # Get the hindsight module's path on disk to add to sys.path, so we can find templates and static files
    module_path = os.path.dirname(pyhindsight.__file__)
    sys.path.insert(0, module_path)

    # Loop through all paths in system path, to pick up all potential locations for templates and static files.
    # Paths can get weird when the program is run from a different directory, or when the packaged exe is unpacked.
    for potential_path in sys.path:
        potential_template_path = potential_path
        if os.path.isdir(potential_template_path):
            # Insert the current plugin location to the system path, so bottle can find the templates
            bottle.TEMPLATE_PATH.insert(0, potential_template_path)

        potential_static_path = os.path.join(potential_path, 'static')
        if os.path.isdir(potential_static_path):
            STATIC_PATH = potential_static_path

    # SECURITY: bind to localhost only. Hindsight is a single-operator forensic
    # tool — the profile/cache/log paths submitted via the GUI are treated as
    # trusted because the operator runs the process at their own privilege and
    # reads only files they could already access. That assumption holds ONLY
    # while the server is loopback-bound. Do NOT change host to 0.0.0.0 (or
    # otherwise expose it): combined with running at a higher privilege than the
    # requester, it turns those operator-supplied paths into a genuine
    # arbitrary-file-read (CWE-22). See dismissed code-scanning alert py/path-injection.
    #
    # Loopback alone does not cover the operator's own browser, where any open page
    # can reach this port. check_request() handles that.
    bottle.run(host=HOST, port=PORT, debug=True)


if __name__ == "__main__":
    main()
