"""Short-lived capabilities and checked operations for project chat runs."""

import base64
import difflib
import fnmatch
import hashlib
import ipaddress
import os
import re
import secrets
import stat
import subprocess
import threading
import time
from urllib.parse import urlsplit

from flask import request

from agent_policy import CATALOG, CLARIFICATION_TOOL, WRITES, covers, decide_tool, normalize_project_path, utf8_size


RUN_TTL = 20 * 60
APPROVAL_TTL = 120
SWEEP_INTERVAL = 15
MAX_RUNS = 12
MAX_READ = 5 * 1024 * 1024
MAX_PREVIEW = 256 * 1024
MAX_LINES = 3000
MAX_TREE = 3000
MAX_MUTATIONS = 128
ACCESS = {'simulate': 0, 'confirm': 1, 'auto': 2}
GIT_REF = re.compile(r'[0-9a-fA-F]{4,40}(?:~[0-9]{1,6})?')
CHATGPT_CONNECTION = re.compile(r'/chatgpt/[a-zA-Z0-9_-]+/chat/completions')
MAX_RUN_BODY = 1100000


class Denied(Exception):
    def __init__(self, reason, status=403):
        self.reason = reason
        self.status = status


def project_entry(registry, pid):
    return next((entry for entry in registry['projects'] if entry.get('id') == pid), {})


def revoke_project(sessions, account_id, pid):
    """Called inside the session lock when the project authorizations narrow."""
    for session in sessions.values():
        if os.path.normcase(session['accountId']) == os.path.normcase(account_id):
            runs = session.get('runs', {})
            for key, run in list(runs.items()):
                if run['project'] == pid:
                    del runs[key]


def _identity(info):
    return info.st_dev, info.st_ino


def _is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool((getattr(info, 'st_file_attributes', 0) or 0) & 0x400)


def _target(root, path, safe_path):
    path = normalize_project_path(path)
    if path == '.':
        return root
    expected = os.path.join(root, *path.split('/')) if path else ''
    resolved = safe_path(root, path) if path else None
    if not resolved or os.path.normcase(resolved) != os.path.normcase(expected):
        raise Denied('invalid_path')
    current = root
    for part in path.split('/'):
        current = os.path.join(current, part)
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            break
        if _is_link(info) or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise Denied('invalid_path')
        if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
            raise Denied('invalid_path')
    return resolved


def _bytes(path, limit):
    # Check the opened object too. Other local processes can still change
    # directory entries concurrently, especially on platforms without dir_fd.
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Denied('invalid_path')
        if info.st_size > limit:
            raise Denied('size_limit', 413)
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise Denied('size_limit', 413)
    return data


def _read_result(path, data, args):
    try:
        content = data.decode('utf-8')
    except UnicodeDecodeError:
        return {'path': path, 'binary': True, 'content_b64': base64.b64encode(data).decode('ascii')}
    if 'startLine' in args or 'endLine' in args:
        content = '\n'.join(content.split('\n')[int(args.get('startLine', 1)) - 1:int(args.get('endLine', 1000000))])
    return {'path': path, 'binary': False, 'content': content}


def _entries(root, scope, safe_path, ignored, *, strict=False):
    """Traverse the selected tree only, skipping link and blocked entries."""
    stack = [(scope, _target(root, scope, safe_path))]
    count = 0
    while stack:
        rel_dir, directory = stack.pop()
        if not directory or not os.path.isdir(directory):
            raise Denied('invalid_path')
        with os.scandir(directory) as entries:
            for entry in entries:
                count += 1
                if count > (MAX_MUTATIONS if strict else MAX_TREE):
                    if strict:
                        raise Denied('size_limit', 413)
                    return
                rel = entry.name if rel_dir == '.' else rel_dir + '/' + entry.name
                if not strict and (entry.name in ignored or entry.name.startswith('.')):
                    continue
                try:
                    target = _target(root, rel, safe_path)
                    info = os.lstat(target)
                except (Denied, OSError):
                    if strict:
                        raise Denied('invalid_path') from None
                    continue
                is_dir = stat.S_ISDIR(info.st_mode)
                yield rel, info, is_dir
                if is_dir:
                    stack.append((rel, target))


def _git_bytes(root, path, ref, limit):
    if not isinstance(ref, str) or not GIT_REF.fullmatch(ref):
        raise Denied('invalid_arguments')
    git_dir = os.path.join(root, '.git')
    if not os.path.isdir(git_dir) or _is_link(os.lstat(git_dir)):
        raise Denied('not_found', 404)
    objects = os.path.join(git_dir, 'objects')
    if (os.path.lexists(os.path.join(git_dir, 'commondir')) or
            os.path.lexists(os.path.join(objects, 'info', 'alternates')) or
            any(os.path.lexists(path) and _is_link(os.lstat(path)) for path in
                (objects, os.path.join(objects, 'info'), os.path.join(objects, 'pack')))):
        raise Denied('tool_disabled')
    packs = os.path.join(objects, 'pack')
    if os.path.isdir(packs) and any(name.endswith('.promisor') for name in os.listdir(packs)):
        raise Denied('tool_disabled')
    # cat-file reads blobs without applying filters or hooks. Disable lazy
    # fetch, inherited Git overrides and replacement objects.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith('GIT_')}
    env.update(GIT_NO_LAZY_FETCH='1', GIT_NO_REPLACE_OBJECTS='1', GIT_TERMINAL_PROMPT='0',
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
    blob = f'{ref}:{path}'
    cmd = ['git', '--git-dir=' + git_dir, 'cat-file']
    try:
        size = subprocess.run(cmd + ['-s', blob], cwd=root, env=env, capture_output=True, timeout=5)
        if size.returncode:
            raise Denied('not_found', 404)
        if int(size.stdout) > limit:
            raise Denied('size_limit', 413)
        data = subprocess.run(cmd + ['blob', blob], cwd=root, env=env, capture_output=True, timeout=5)
    except (ValueError, OSError, subprocess.SubprocessError):
        raise Denied('operation_failed', 409) from None
    if data.returncode:
        raise Denied('not_found', 404)
    if len(data.stdout) > limit:
        raise Denied('size_limit', 413)
    return data.stdout


def _snapshot(path):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return ('missing',), None
    if stat.S_ISDIR(info.st_mode):
        return ('directory', *_identity(info)), None
    data = _bytes(path, MAX_PREVIEW)
    return ('file', *_identity(info), info.st_mtime_ns, hashlib.sha256(data).digest()), data


def _diff(path, before, after):
    if before is None and after is None:
        return ''
    try:
        before_text = before.decode('utf-8') if before is not None else ''
        after_text = after.decode('utf-8') if after is not None else ''
    except UnicodeDecodeError:
        raise Denied('preview_unavailable') from None
    if len(before_text) + len(after_text) > MAX_PREVIEW:
        raise Denied('preview_unavailable')
    if before_text.count('\n') + after_text.count('\n') > MAX_LINES:
        raise Denied('preview_unavailable')
    # Keep CR/LF and last-line differences visible in plain text.
    def lines(value):
        return [line[:-2] + ' ⟨CRLF⟩\n' if line.endswith('\r\n') else
                line if line.endswith('\n') else line + ' ⟨EOF⟩\n'
                for line in value.splitlines(keepends=True)]

    return ''.join(difflib.unified_diff(lines(before_text), lines(after_text),
                                       fromfile=path if before is not None else '/dev/null',
                                       tofile=path if after is not None else '/dev/null'))


def _patch_text(old, name, args):
    if old is None:
        raise Denied('not_found', 404)
    try:
        text = old.decode('utf-8')
    except UnicodeDecodeError:
        raise Denied('preview_unavailable') from None
    if name == 'replace_in_files':
        find, replacement = args['find'], args.get('replace', '')
        size = len(old) + text.count(find) * (utf8_size(replacement) - utf8_size(find))
        if size > MAX_PREVIEW:
            raise Denied('size_limit', 413)
        text = text.replace(find, replacement)
    else:
        for edit in args.get('edits', [args]):
            needle = edit['old_str']
            first = text.find(needle)
            if first < 0 or text.find(needle, first + 1) >= 0:
                raise Denied('edit_mismatch', 409)
            replacement = edit.get('new_str', '')
            if utf8_size(text) + utf8_size(replacement) - utf8_size(needle) > MAX_PREVIEW:
                raise Denied('size_limit', 413)
            text = text[:first] + replacement + text[first + len(needle):]
    return text.encode('utf-8')


def _prepare(root, name, args, scope, safe_path, ignored):
    effect = CATALOG[name]['effect']
    actions, previews, seen = [], [], set()

    def add(path, operation, *, content=None, source=None, create_only=False):
        path = normalize_project_path(path)
        full = _target(root, path, safe_path)
        key = os.path.normcase(full)
        if key in seen or len(actions) >= MAX_MUTATIONS:
            raise Denied('overlapping_targets')
        seen.add(key)
        if operation in {'write', 'copy', 'move', 'mkdir'} and not os.path.isdir(os.path.dirname(full)):
            raise Denied('missing_parent', 409)
        before, old = _snapshot(full)
        if operation in {'write', 'copy', 'move'} and (before[0] == 'directory' or create_only and before[0] != 'missing'):
            raise Denied('target_exists', 409)
        if operation == 'mkdir' and before[0] != 'missing':
            raise Denied('target_exists', 409)
        if operation == 'delete' and before[0] != 'file' or operation == 'rmdir' and before[0] != 'directory':
            raise Denied('not_found', 404)
        source_state = None
        if source:
            source = normalize_project_path(source)
            source_full = _target(root, source, safe_path)
            if os.path.normcase(source_full) in seen:
                raise Denied('overlapping_targets')
            seen.add(os.path.normcase(source_full))
            source_state, content = _snapshot(source_full)
            if source_state[0] != 'file':
                raise Denied('preview_unavailable')
        if effect == 'edit':
            content = _patch_text(old, name, args)
        if content is not None and len(content) > MAX_PREVIEW:
            raise Denied('size_limit', 413)
        preview = _diff(path, old, content)
        if operation == 'move':
            preview = _diff(source, content, None) + preview
        parent = _identity(os.stat(os.path.dirname(full)))
        actions.append((path, operation, before, content, source, source_state, parent))
        item = {'path': path, 'operation': operation, 'source': source, 'diff': preview}
        if effect == 'write' and old and len(old) > 2000 and len(content) * 2 < len(old):
            item['shrink'] = {'oldSize': len(old), 'newSize': len(content)}
        previews.append(item)

    if effect in {'copy', 'move'}:
        for item in args.get('items', [args]):
            add(item['to'], effect, source=item['from'], create_only=not item.get('overwrite'))
    elif name == 'write_files':
        for item in args['files']:
            add(item['path'], 'write', content=item['content'].encode(), create_only=item.get('createOnly'))
    else:
        for path in args.get('paths', [args.get('path')]):
            path = normalize_project_path(path)
            if effect == 'rmdir':
                entries = sorted(_entries(root, path, safe_path, ignored, strict=True),
                                 key=lambda entry: entry[0].count('/'), reverse=True)
                for rel, _, is_dir in entries:
                    if not covers([], scope['writeDirs'], rel):
                        raise Denied('outside_scope')
                    add(rel, 'rmdir' if is_dir else 'delete')
                add(path, 'rmdir')
            elif effect == 'git-restore':
                _target(root, path, safe_path)
                add(path, 'write', content=_git_bytes(root, path, args['hash'], MAX_PREVIEW))
            else:
                operation = 'write' if effect == 'edit' else effect
                content = args['content'].encode() if 'content' in args else None
                add(path, operation, content=content, create_only=name == 'create_file')
    if sum(utf8_size(item['diff']) for item in previews) > MAX_PREVIEW:
        raise Denied('preview_unavailable')
    return actions, previews


def _verify(root, action, safe_path):
    path, _, before, _, source, source_state, parent = action
    full = _target(root, path, safe_path)
    src = _target(root, source, safe_path) if source else None
    if (_identity(os.stat(os.path.dirname(full))) != parent or _snapshot(full)[0] != before or
            (src and _snapshot(src)[0] != source_state)):
        raise Denied('stale_preview', 409)
    return full, src


def _apply(root, action, safe_path, atomic_write):
    full, source = _verify(root, action, safe_path)
    _, operation, _, content, *_ = action
    if operation in {'write', 'copy'}:
        atomic_write(full, content)
    elif operation == 'move':
        os.replace(source, full)
    elif operation == 'delete':
        os.unlink(full)
    elif operation == 'mkdir':
        os.mkdir(full)
    elif operation == 'rmdir':
        os.rmdir(full)


def loopback_model_addresses(endpoint):
    """Pin recognized local model endpoints without asking a DNS resolver."""
    host = urlsplit(endpoint).hostname
    if host == 'localhost':
        return ('::1', '127.0.0.1')
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return ()
    return (host,) if address.is_loopback else ()


def _target_approved(target, purpose):
    if (not isinstance(target, dict) or set(target) - {'endpoint', 'model', 'categories', 'connection', 'loopbackOnly'} or
            not {'endpoint', 'model', 'categories'} <= set(target) or
            not isinstance(target['endpoint'], str) or not 1 <= utf8_size(target['endpoint']) <= 2048 or
            not isinstance(target['model'], str) or not 1 <= utf8_size(target['model']) <= 512 or
            not isinstance(target['categories'], list)):
        return False
    categories = target['categories']
    allowed = ('task', 'attachments', 'project', 'plan') if purpose == 'main' else ('task', 'settings')
    if (not 1 <= len(categories) <= len(allowed) or 'task' not in categories or
            any(category not in allowed for category in categories) or len(set(categories)) != len(categories)):
        return False
    endpoint = target['endpoint']
    connection = target.get('connection', '')
    loopback_only = target.get('loopbackOnly', False)
    if (not isinstance(connection, str) or utf8_size(connection) > 256 or type(loopback_only) is not bool or
        loopback_only and (purpose != 'main' or connection)):
        return False
    if connection:
        return endpoint == 'https://api.openai.com/v1/responses' and bool(CHATGPT_CONNECTION.fullmatch(connection))
    if any(ord(char) <= 32 or ord(char) == 127 for char in endpoint) or any(char in endpoint for char in '\\?#'):
        return False
    try:
        address = urlsplit(endpoint)
        return (address.scheme in ('http', 'https') and bool(address.hostname) and address.username is None and
                (not loopback_only or bool(loopback_model_addresses(endpoint))))
    except ValueError:
        return False


def _run_json():
    if request.content_length is not None and request.content_length > MAX_RUN_BODY:
        raise Denied('size_limit', 413)
    if request.content_length is None and request.is_json:
        raise Denied('invalid_arguments', 400)
    return request.get_json(silent=True)


def register_agent_runs(app, auth, ok, error, lock, registry, save_registry, project_root, safe_path,
                        ignored, atomic_write, sessions):
    def outcome(reason, status=403):
        return ok({'error': reason, 'decision': 'deny', 'reason': reason}, status)

    def live(session, token):
        runs = session.get('runs', {})
        run = runs.get(token)
        if not run or session.get('retired') or run['expires'] <= time.monotonic():
            runs.pop(token, None)
            raise Denied('inactive_run', 410)
        root = project_root(run['project'], session)
        if root != run['root'] or not root or _identity(os.stat(root)) != run['root_id']:
            runs.pop(token, None)
            raise Denied('inactive_run', 410)
        return run

    sweeper = None

    def sweep():
        nonlocal sweeper
        with lock:
            sweeper = None
            now = time.monotonic()
            remaining = False
            for session in sessions.values():
                runs = session.get('runs', {})
                for token, run in list(runs.items()):
                    if run['expires'] <= now:
                        del runs[token]
                    elif 'pending' in run and run['pending']['expires'] <= now:
                        del run['pending']
                remaining = remaining or bool(runs)
            if remaining:
                schedule_sweep()

    def schedule_sweep():
        nonlocal sweeper
        if sweeper is None:
            sweeper = threading.Timer(SWEEP_INTERVAL, sweep)
            sweeper.daemon = True
            sweeper.start()

    @app.route('/agent/projects/<pid>/access', methods=['PUT', 'OPTIONS'])
    @auth
    def set_access(session, pid):
        body = request.get_json(silent=True)
        if (request.headers.get('X-Agent-Context') != 'manual' or not isinstance(body, dict) or
                not isinstance(body.get('access'), str) or body['access'] not in ACCESS):
            return outcome('invalid_arguments')
        with lock:
            data = registry(session)
            entry = project_entry(data, pid)
            if not entry:
                return error('Project not found.', 404)
            chosen = body['access']
            if ACCESS[chosen] < ACCESS.get(entry.get('access'), ACCESS['confirm']):
                revoke_project(sessions, session['accountId'], pid)
            entry['access'] = chosen
            save_registry(session, data)
        return ok({'access': chosen})

    @app.route('/agent/runs', methods=['POST', 'OPTIONS'])
    @auth
    def start(session):
        try:
            body = _run_json()
            if request.headers.get('X-Agent-Context') != 'composer' or not isinstance(body, dict):
                raise Denied('invalid_arguments', 400)
            if set(body) != {'project', 'projectPath', 'chat', 'scope', 'targets'}:
                raise Denied('invalid_arguments', 400)
            pid, chat, wanted = body['project'], body['chat'], body['scope']
            displayed_path = body['projectPath']
            if (not isinstance(pid, str) or not isinstance(chat, str) or not 1 <= utf8_size(chat) <= 128 or
                not isinstance(displayed_path, str) or not 1 <= utf8_size(displayed_path) <= 32768):
                raise Denied('invalid_arguments', 400)
            if (not isinstance(wanted, dict) or
                set(wanted) != {'mode', 'access', 'read', 'readDirs', 'write', 'writeDirs', 'automatic', 'git'} or
                wanted['mode'] not in ('analyze', 'edit') or
                not isinstance(wanted['access'], str) or wanted['access'] not in ACCESS or
                any(type(wanted[key]) is not bool for key in ('automatic', 'git'))):
                raise Denied('invalid_arguments', 400)
            targets = body['targets']
            if (not isinstance(targets, dict) or 'main' not in targets or set(targets) - {'main', 'planner'} or
                any(not _target_approved(target, purpose) for purpose, target in targets.items()) or
                ('planner' in targets) != ('plan' in targets['main']['categories']) or
                ('planner' in targets and wanted['mode'] != 'edit')):
                raise Denied('invalid_recipient', 400)
            with lock:
                root = project_root(pid, session)
                if session.get('retired') or not root:
                    raise Denied('inactive_run', 410)
                if os.path.normcase(os.path.normpath(displayed_path)) != os.path.normcase(root):
                    raise Denied('project_path_changed', 409)
                entry = project_entry(registry(session), pid)
                scope = {key: wanted[key] for key in ('mode', 'access', 'automatic', 'git')}
                project_access = entry.get('access', 'confirm')
                if scope['mode'] == 'edit' and scope['access'] == 'auto' and project_access != 'auto':
                    raise Denied('autonomy_opt_in')
                scope['access'] = min(scope['access'], project_access, key=lambda value: ACCESS.get(value, 1))
                scope['checkpoints'] = bool(entry.get('checkpoints'))
                for key in ('read', 'readDirs', 'write', 'writeDirs'):
                    values = wanted[key]
                    if not isinstance(values, list) or len(values) > 32:
                        raise Denied('invalid_arguments', 400)
                    scope[key] = []
                    for value in values:
                        path = normalize_project_path(value)
                        if not path or (path == '.' and not key.endswith('Dirs')):
                            raise Denied('invalid_path')
                        full = _target(root, path, safe_path)
                        if key.startswith('read') and not (os.path.isdir(full) if key.endswith('Dirs') else os.path.isfile(full)):
                            raise Denied('invalid_path')
                        if path not in scope[key]:
                            scope[key].append(path)
                if scope['mode'] == 'analyze':
                    scope['write'], scope['writeDirs'], scope['automatic'] = [], [], False
                if any(scope[key] for key in ('read', 'readDirs', 'write', 'writeDirs')) and 'project' not in targets['main']['categories']:
                    raise Denied('invalid_recipient', 400)
                scope['direct'] = scope['mode'] == 'analyze' and len(scope['read']) == 1 and not scope['readDirs'] and not scope['git']
                scope['suspicious'] = False
                runs = session.setdefault('runs', {})
                now = time.monotonic()
                for key, other in list(runs.items()):
                    if other['expires'] <= now or other['chat'] == chat:
                        del runs[key]
                if len(runs) >= MAX_RUNS:
                    raise Denied('run_limit', 429)
                token = secrets.token_urlsafe(24)
                runs[token] = {'project': pid, 'chat': chat, 'root': root, 'root_id': _identity(os.stat(root)),
                               'scope': scope, 'targets': targets, 'expires': now + RUN_TTL}
                schedule_sweep()
                presentation_tools = [] if scope['direct'] else [CLARIFICATION_TOOL['name']]
                return ok({'run': token, 'scope': scope, 'presentationTools': presentation_tools})
        except Denied as exc:
            return outcome(exc.reason, exc.status)
        except OSError:
            return outcome('operation_failed', 409)

    def run_action(session, token, endpoint):
        if request.headers.get('X-Agent-Context') != 'run':
            return outcome('inactive_run')
        try:
            body = _run_json()
            with lock:
                run = live(session, token)
                scope, root = run['scope'], run['root']
                if endpoint == 'DELETE':
                    del session['runs'][token]
                    return ok()
                if endpoint == 'review':
                    if not isinstance(body, dict) or set(body) != {'suspicious'} or body['suspicious'] is not True:
                        raise Denied('invalid_arguments', 400)
                    scope['suspicious'] = True
                    return ok()
                if endpoint == 'read':
                    if not scope['direct'] or body != {}:
                        raise Denied('outside_scope')
                    path = scope['read'][0]
                    return ok(_read_result(path, _bytes(_target(root, path, safe_path), MAX_READ), {}))
                if endpoint == 'decision':
                    if (not isinstance(body, dict) or set(body) != {'id', 'accepted'} or
                        type(body['accepted']) is not bool or not isinstance(body['id'], str)):
                        raise Denied('invalid_arguments', 400)
                    pending = run.get('pending')
                    if not pending or pending['id'] != body['id']:
                        raise Denied('stale_preview', 409)
                    del run['pending']
                    if not body['accepted']:
                        return ok({'rejected': True})
                    if pending['expires'] <= time.monotonic():
                        raise Denied('stale_preview', 409)
                    name, args, actions = (pending[key] for key in ('name', 'args', 'actions'))
                    required_decision = 'confirm'
                    if decide_tool(name, args, scope)[0] != required_decision:
                        raise Denied('stale_preview', 409)
                else:
                    if not isinstance(body, dict) or set(body) != {'name', 'args'}:
                        raise Denied('invalid_arguments', 400)
                    name, args = body['name'], body['args']
                    decision, reason = decide_tool(name, args, scope)
                    if decision == 'deny':
                        raise Denied(reason)
                    effect = CATALOG[name]['effect']
                    if effect not in WRITES:
                        return ok(read_tool(root, name, args, effect))
                    if decision == 'simulate':
                        for path in mutation_paths(args):
                            _target(root, path, safe_path)
                        return ok({'simulated': True, 'decision': decision, 'reason': reason})
                    actions, preview = _prepare(root, name, args, scope, safe_path, ignored)
                    if scope['access'] == 'auto' and any('shrink' in item for item in preview):
                        raise Denied('manual_review_required')
                    if decision == 'confirm':
                        pending = run.get('pending')
                        if pending and pending['expires'] > time.monotonic():
                            raise Denied('approval_pending', 409)
                        approval = secrets.token_urlsafe(24)
                        run['pending'] = {'id': approval, 'name': name, 'args': args, 'actions': actions,
                                          'expires': time.monotonic() + APPROVAL_TTL}
                        return ok({'decision': 'confirm', 'reason': 'confirmation_required',
                                   'approval': approval, 'preview': preview})
                    required_decision = 'allow'
                for action in actions:
                    _verify(root, action, safe_path)
                # Check that a recursive delete still covers the exact tree
                # shown, before the first removal. rmdir never removes new entries.
                planned = {action[0] for action in actions}
                for path, operation, *_ in actions:
                    if operation == 'rmdir' and any(rel not in planned for rel, _, _ in
                                                   _entries(root, path, safe_path, ignored, strict=True)):
                        raise Denied('stale_preview', 409)
            results = []
            for action in actions:
                try:
                    with lock:
                        current = live(session, token)
                        new_decision, reason = decide_tool(name, args, current['scope'])
                        if new_decision != required_decision:
                            raise Denied(reason)
                        _apply(root, action, safe_path, atomic_write)
                        results.append({'path': action[0], 'ok': True})
                except (Denied, OSError) as exc:
                    results.append({'path': action[0], 'error': exc.reason if isinstance(exc, Denied) else 'operation_failed'})
                    return ok({'ok': False, 'files': results, 'error': results[-1]['error']})
            return ok({'ok': True, 'files': results, 'decision': 'allow',
                       'reason': 'human_approved' if endpoint == 'decision' else 'permitted'})
        except Denied as exc:
            return outcome(exc.reason, exc.status)
        except FileNotFoundError:
            return outcome('not_found', 404)
        except OSError:
            return outcome('operation_failed', 409)

    def mutation_paths(args):
        if 'items' in args or 'from' in args:
            return [item[key] for item in args.get('items', [args]) for key in ('from', 'to')]
        if 'files' in args:
            return [item['path'] for item in args['files']]
        return args.get('paths', [args.get('path')])

    def read_tool(root, name, args, effect):
        if effect == 'display':
            return {'ok': True}
        if effect in {'read', 'git-read'}:
            files = []
            budget = MAX_READ
            for path in args.get('paths', [args.get('path')]):
                path = normalize_project_path(path)
                full = _target(root, path, safe_path)
                data = _git_bytes(root, path, args['hash'], budget) if effect == 'git-read' else _bytes(full, budget)
                budget -= len(data)
                files.append(_read_result(path, data, args))
            return {'files': files} if name == 'read_files' else files[0]
        scope_path = normalize_project_path(args['path'])
        entries = _entries(root, scope_path, safe_path, ignored)
        if name == 'list_files':
            pattern = args.get('pattern', '*')
            return {'files': [{'path': path, 'size': info.st_size} for path, info, is_dir in entries
                              if not is_dir and fnmatch.fnmatchcase(path, pattern)]}
        matches = []
        term = args['query'] if args.get('caseSensitive') else args['query'].casefold()
        budget = MAX_READ
        for path, info, is_dir in entries:
            if is_dir or info.st_size > budget:
                continue
            try:
                raw = _bytes(_target(root, path, safe_path), budget)
                budget -= len(raw)
                for index, line in enumerate(raw.decode('utf-8').splitlines(), 1):
                    if term in (line if args.get('caseSensitive') else line.casefold()):
                        matches.append({'path': path, 'line': index, 'text': line[:300]})
                        if len(matches) >= 200:
                            return {'matches': matches, 'truncated': True}
            except (OSError, UnicodeDecodeError, Denied):
                continue
        return {'matches': matches}

    @app.route('/agent/runs', methods=['DELETE'])
    @auth
    def end(session):
        return run_action(session, request.headers.get('X-Agent-Run'), 'DELETE')

    @app.route('/agent/runs/<any(read,tool,decision,review):endpoint>', methods=['POST', 'OPTIONS'])
    @auth
    def action(session, endpoint):
        return run_action(session, request.headers.get('X-Agent-Run'), endpoint)

    return live
