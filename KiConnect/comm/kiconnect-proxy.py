from flask import Flask, request, Response, send_from_directory, abort
import requests
import ipaddress
import socket
import os
import re
import json
import time
import sys
import threading
import contextlib
import tempfile
import webbrowser
import shutil
import signal
import base64
from collections import defaultdict
from functools import wraps
from urllib.parse import urlparse, unquote
try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:
    print('[ERROR] "cryptography" package not installed. Run: pip install cryptography')
    sys.exit(1)

port = 5000

app = Flask(__name__, static_folder=None)

# Directories
STATIC_DIR = os.path.realpath(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR   = os.path.join(STATIC_DIR, 'datas')
os.makedirs(DATA_DIR, exist_ok=True)

# Projects (coding-agent) point at real, user-chosen folders, re-confined to
# that folder on every call (see _project_root_for_id/_safe_rel_path). Can't
# be registered if it equals/encloses STATIC_DIR/DATA_DIR. The id->path
# mapping lives encrypted at rest in datas/<accountId>/agent_projects.json;
# the AES key is derived client-side, held in RAM only.

# Strict Origin / Host Check
ALLOWED_ORIGINS = {
    f'http://localhost:{port}',
    f'http://127.0.0.1:{port}',
}

# Max Size (DoS-Protection)
MAX_BODY_SIZE  = 50  * 1024 * 1024   # 50 MB for proxy requests
MAX_STORE_SIZE = 100 * 1024 * 1024   # 100 MB pro Storage-entry
app.config['MAX_CONTENT_LENGTH'] = MAX_STORE_SIZE

# Storage lock (thread-safe file I/O). RLock, not Lock: endpoints wrap
# "load, check, save" as one nested acquire by the same thread - a plain
# Lock would deadlock there.
_store_lock = threading.RLock()

# Input validation. accountId: timestamp + random part, e.g.
# "1718000000000_ab3f7". key: config, providers, profiles, folders, chats, ...
_SAFE_ID_RE  = re.compile(r'^[A-Za-z0-9_\-]{1,128}$')
_SAFE_KEY_RE = re.compile(r'^[A-Za-z0-9_\-]{1,64}$')
# Only the browser-owned sections saved by _js/auth/storage.js. Server
# registries share the directory but are accessed via _key_path internally.
_STORE_KEYS = frozenset({
    'config', 'providers', 'profiles', 'profileFolders', 'folders', 'chats',
    'current_chat', 'sidebar_w', 'sidebar_collapsed',
})
_REGISTRIES = {'agent_projects': 'projects', 'kb_registry': 'knowledgeBases',
               'chatgpt_connections': 'connections'}

def _valid_id(v):  return bool(_SAFE_ID_RE.match(v or ''))
def _valid_key(v): return bool(_SAFE_KEY_RE.match(v or ''))

def _account_dir(account_id):
    if not _valid_id(account_id): return None
    path = os.path.realpath(os.path.join(DATA_DIR, account_id))
    if not path.startswith(DATA_DIR + os.sep): return None
    return path

def _key_path(account_id, key):
    adir = _account_dir(account_id)
    if not adir: return None
    if not _valid_key(key): return None
    path = os.path.realpath(os.path.join(adir, key + '.json'))
    if not path.startswith(adir + os.sep): return None
    return path

def _registry_path():
    return os.path.join(DATA_DIR, '_registry.json')

# Atomarer Schreibvorgang
def _atomic_write(target_path, data_bytes):
    """Write atomically via temp file + os.replace(). Falls back to a direct
    write if os.replace() keeps failing due to file locking (AV scanners,
    Nextcloud, ...). Must be called inside _store_lock."""
    tmp = target_path + '.tmp'
    with open(tmp, 'wb') as f:
        f.write(data_bytes)
    for attempt in range(8):
        try:
            os.replace(tmp, target_path)
            return
        except PermissionError:
            time.sleep(0.15 * (attempt + 1))
    # Last-resort fallback: direct write
    with open(target_path, 'wb') as fw:
        fw.write(data_bytes)
    try:
        os.remove(tmp)
    except Exception:
        pass


# /store/ - Account registry
@app.route('/store/', methods=['GET', 'PUT', 'OPTIONS'])
@app.route('/store',  methods=['GET', 'PUT', 'OPTIONS'])
def store_registry():
    if request.method == 'OPTIONS':
        return Response('', 204, headers={**CORS_HEADERS, **SECURITY_HEADERS})
    rpath = _registry_path()

    if request.method in ('GET', 'HEAD'):
        with _store_lock:
            if not os.path.isfile(rpath):
                return Response('[]', 200, content_type='application/json')
            with open(rpath, 'rb') as f:
                return Response(f.read(), 200, content_type='application/json')


    # PUT - uses shared _atomic_write helper
    body = request.get_data()
    if len(body) > MAX_STORE_SIZE:
        return Response('{"error":"Body too large."}', 413, content_type='application/json')
    try: json.loads(body)
    except Exception:
        return Response('{"error":"Invalid JSON."}', 400, content_type='application/json')
    with _store_lock:
        _atomic_write(rpath, body)
    return Response('{"ok":true}', 200, content_type='application/json')
    


# /store/<accountId> - Keys auflisten / ganzes Konto-Verzeichnis löschen
@app.route('/store/<account_id>', methods=['GET', 'DELETE', 'OPTIONS'])
def store_list(account_id):
    if request.method == 'OPTIONS':
        return Response('', 204, headers={**CORS_HEADERS, **SECURITY_HEADERS})
    adir = _account_dir(account_id)
    if not adir:
        return Response('{"error":"Invalid account ID."}', 400, content_type='application/json')

    if request.method == 'DELETE':
        # A directory delete must not bypass the per-key registry boundary.
        with _store_lock:
            if any(os.path.exists(os.path.join(adir, name + '.json')) for name in _REGISTRIES):
                sess = _agent_session_or_401()
                if not sess or sess['accountId'] != account_id:
                    return _agent_error('Unlock this account before deleting it.', 401)
            if os.path.isdir(adir):
                shutil.rmtree(adir)
            _invalidate_account_sessions(account_id)
        return Response('{"ok":true}', 200, content_type='application/json')

    with _store_lock:
        if not os.path.isdir(adir):
            return Response('[]', 200, content_type='application/json')
        keys = [f[:-5] for f in os.listdir(adir)
                if f.endswith('.json') and f[:-5] in _STORE_KEYS]
    return Response(json.dumps(keys), 200, content_type='application/json')


# /store/<accountId>/<key> - Lesen / Schreiben / Loeschen
@app.route('/store/<account_id>/<key>', methods=['GET', 'PUT', 'DELETE', 'OPTIONS'])
def store_key(account_id, key):
    if request.method == 'OPTIONS':
        return Response('', 204, headers={**CORS_HEADERS, **SECURITY_HEADERS})
    if key not in _STORE_KEYS:
        abort(404)
    fpath = _key_path(account_id, key)
    if not fpath:
        return Response('{"error":"Invalid ID or key."}', 400, content_type='application/json')

    if request.method in ('GET', 'HEAD'):
        with _store_lock:
            if not os.path.isfile(fpath):
                return Response('null', 200, content_type='application/json')
            with open(fpath, 'rb') as f:
                return Response(f.read(), 200, content_type='application/json')

    if request.method == 'PUT':
        #  - uses shared _atomic_write helper
        body = request.get_data()
        if len(body) > MAX_STORE_SIZE:
            return Response('{"error":"Body too large."}', 413, content_type='application/json')
        try: json.loads(body)
        except Exception:
            return Response('{"error":"Invalid JSON."}', 400, content_type='application/json')
        adir = _account_dir(account_id)
        with _store_lock:
            os.makedirs(adir, exist_ok=True)
            try:
                _atomic_write(fpath, body)
            except Exception as e:
                return Response(f'{{"error":"Write failed: {e}"}}', 500, content_type='application/json')
        return Response('{"ok":true}', 200, content_type='application/json')
        

    if request.method == 'DELETE':
        with _store_lock:
            if os.path.isfile(fpath):
                os.remove(fpath)
        return Response('{"ok":true}', 200, content_type='application/json')


#  Agent API - file operations for the coding-agent feature. Every path is
#  re-resolved and re-confined to its project root on every call - never
#  trust a previously-checked path.
MAX_AGENT_FILE_SIZE = 5 * 1024 * 1024          # 5 MB per file (read + write)
MAX_AGENT_TREE_ENTRIES = 4000                  # safety cap for huge folders
AGENT_IGNORE_DIRS = {
    '.git', 'node_modules', '__pycache__', '.venv', 'venv', 'env',
    'dist', 'build', '.idea', '.vscode', '.pytest_cache', '.mypy_cache',
    'target', '.next', '.svelte-kit',
}

def _is_git_component(segment):
    # Win32 ignores trailing dots/spaces in path components, so spellings
    # such as ".git." can resolve to the actual .git metadata directory.
    if os.name == 'nt':
        segment = segment.rstrip(' .')
    return segment.casefold() == '.git'

def _path_has_git_component(path):
    normalized = os.path.normpath(path).replace('\\', '/')
    return any(_is_git_component(part) for part in normalized.split('/'))

# Files the agent may never touch - secrets, credentials, sandbox-escape risks.
AGENT_BLOCKED_SUFFIXES = ('.env', '.key', '.pem', '.pfx', '.p12', '.crt')
AGENT_BLOCKED_NAMES = {'.env', 'id_rsa', 'id_ed25519', '.npmrc', '.pypirc'}
_SAFE_PROJECT_ID_RE = re.compile(r'^p_[A-Za-z0-9]{1,64}$')
# A commit-ish the endpoints accept: abbreviated hex sha, optionally with a
# trailing ~N suffix (e.g. "a1b2c3d~1"). Rejects anything else (branch
# names, flags, ...) since these values flow into `git` subprocess argv.
_SAFE_GIT_REF_RE = re.compile(r'^[0-9a-fA-F]{4,40}(~[0-9]+)?$')
# Milestone tag names (user-chosen labels, e.g. "before-refactor"). Kept
# deliberately narrow - no slashes/spaces/leading dashes - since these also
# flow straight into `git` subprocess argv as ref names.
_SAFE_TAG_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$')
_MILESTONE_TAG_PREFIX = 'ms/'
_AGENT_NOTES_REF = 'agent-notes'

# Agent Session (per-account, in-RAM only). The AES-256 key is derived
# client-side and handed to the server once at unlock, kept only in this
# in-memory dict keyed by a random session token - never persisted.
_agent_sessions = {}          # token(str) -> {'accountId': str, 'key': bytes, 'ts': float}
_AGENT_SESSION_TTL = 24 * 3600
# Rotate keys, invalidate sessions and cancel pending sign-ins atomically
# with respect to registry reads/writes. The store lock is re-entrant.
_agent_session_lock = _store_lock

def _drop_session(token):
    sess = _agent_sessions.pop(token, None)
    if sess:
        sess['retired'] = True
        sess.pop('runs', None)
        _cancel_chatgpt_session(token)

def _invalidate_account_sessions(account_id):
    for token, sess in list(_agent_sessions.items()):
        if os.path.normcase(sess['accountId']) == os.path.normcase(account_id):
            _drop_session(token)

def _agent_session_or_401():
    """Look up the caller's agent session from the X-Agent-Session header.
    Returns the session dict, or None if missing/unknown/expired."""
    token = request.headers.get('X-Agent-Session', '')
    with _agent_session_lock:
        sess = _agent_sessions.get(token)
        if not sess:
            return None
        if time.time() - sess['ts'] > _AGENT_SESSION_TTL:
            _drop_session(token)
            return None
        sess['ts'] = time.time()  # sliding expiry on activity
        return sess

def _agent_decrypt(key_bytes, b64_blob):
    """Decrypt a base64(iv[12] || AES-GCM ciphertext+tag) blob - same format
    encryptStr()/encryptObj() in _js/auth/crypto.js produce."""
    raw = base64.b64decode(b64_blob)
    iv, ct = raw[:12], raw[12:]
    plaintext = AESGCM(key_bytes).decrypt(iv, ct, None)
    return json.loads(plaintext.decode('utf-8'))

def _agent_encrypt(key_bytes, obj):
    iv = os.urandom(12)
    ct = AESGCM(key_bytes).encrypt(iv, json.dumps(obj).encode('utf-8'), None)
    return base64.b64encode(iv + ct).decode('ascii')

# Generic encrypted per-account registry (JSON blob under datas/<id>/<key>.json,
# body under `list_field`). Shared by the agent-project registry and the
# knowledge-base registry below - same shape, different key/field names.
def _load_encrypted_registry(sess, storage_key, list_field):
    default = {list_field: []}
    fpath = _key_path(sess['accountId'], storage_key)
    if not fpath or not os.path.isfile(fpath):
        return dict(default)
    with _store_lock:
        with open(fpath, 'r', encoding='utf-8') as f:
            raw = f.read()
    # An unreadable registry is not an empty account. Never overwrite it
    # during unlock or password change.
    blob = json.loads(raw)
    data = _agent_decrypt(sess['key'], blob)
    if not isinstance(data.get(list_field), list):
        raise ValueError('Invalid registry')
    return data

def _save_encrypted_registry(sess, storage_key, data):
    fpath = _key_path(sess['accountId'], storage_key)
    if not fpath:
        return
    blob = _agent_encrypt(sess['key'], data)
    with _store_lock:
        if sess.get('retired'):
            abort(401)
        os.makedirs(os.path.dirname(fpath), exist_ok=True)
        _atomic_write(fpath, json.dumps(blob).encode('utf-8'))

def _load_agent_registry(sess):
    """Read+decrypt this account's project registry (see _key_path())."""
    return _load_encrypted_registry(sess, 'agent_projects', 'projects')

def _save_agent_registry(sess, data):
    _save_encrypted_registry(sess, 'agent_projects', data)

def _is_blocked_root(target):
    """Refuse drive/filesystem roots and anything that equals, encloses, OR
    is nested inside STATIC_DIR/DATA_DIR (e.g. registering DATA_DIR itself,
    a parent of it, or one of its per-account subfolders as an agent
    project would otherwise expose/allow tampering with every account's
    encrypted storage via the agent file-browser/exec endpoints)."""
    drive_root = os.path.realpath(os.path.splitdrive(target)[0] + os.sep) if os.name == 'nt' else '/'
    if target == os.path.realpath(drive_root):
        return True
    for guarded in (STATIC_DIR, DATA_DIR):
        g = os.path.realpath(guarded)
        if target == g or g.startswith(target + os.sep) or target.startswith(g + os.sep):
            return True
    return False

def _project_root_for_id(pid, sess):
    """Resolve a project id to its confined, still-valid real folder path.
    None if the id is unknown, the folder is gone, or it reaches app-owned
    files/Git metadata (re-checked every call, never cached). Requires an
    unlocked agent session."""
    if not _SAFE_PROJECT_ID_RE.match(pid or ''):
        return None
    registry = _load_agent_registry(sess)
    entry = next((p for p in registry['projects'] if p.get('id') == pid), None)
    if not entry:
        return None
    target = os.path.realpath(entry.get('path') or '')
    if not os.path.isdir(target) or _is_blocked_root(target) or _path_has_git_component(target):
        return None
    return target

def _safe_rel_path(project_dir, rel_path, *, check_ancestors=False):
    """Resolve+confine a path inside a project dir. Rejects '..', absolute
    paths, null bytes, blocked filenames, any symlink escape, and paths
    addressing .git metadata directories or pointer files anywhere below the
    project root (config, hooks, etc.). Direct requests to these paths are
    blocked; recursive operations on an ancestor directory can still affect
    nested repositories. A written .git/config with core.fsmonitor,
    core.pager, or hooksPath could run code during a later Git operation.
    This does not constrain the separately opted-in arbitrary shell runner."""
    if not isinstance(rel_path, str) or rel_path.startswith(('/', '\\')) or re.match(r'^[A-Za-z]:', rel_path):
        return None
    rel_path = rel_path.replace('\\', '/').strip('/')
    if not rel_path or '\x00' in rel_path or '..' in rel_path.split('/'):
        return None
    segments = rel_path.split('/')
    if any(_is_git_component(segment) for segment in segments):
        return None
    protected_parts = segments if check_ancestors else [segments[-1]]
    if any(part.lower() in AGENT_BLOCKED_NAMES or part.lower().endswith(AGENT_BLOCKED_SUFFIXES)
           for part in protected_parts):
        return None
    full = os.path.realpath(os.path.join(project_dir, rel_path))
    try:
        common = os.path.commonpath((project_dir, full))
    except ValueError:
        return None
    if os.path.normcase(common) != os.path.normcase(project_dir):
        return None
    # Belt-and-braces: a symlink/junction inside the project could otherwise
    # resolve into a .git/ directory despite the lexical component check.
    real_rel = os.path.relpath(full, project_dir).replace('\\', '/')
    if any(_is_git_component(segment) for segment in real_rel.split('/')):
        return None
    return full

def _agent_error(msg, status=400):
    return Response(json.dumps({'error': msg}), status, content_type='application/json')

def _agent_ok(payload=None, status=200):
    return Response(json.dumps(payload if payload is not None else {'ok': True}),
                    status, content_type='application/json')

# Shared OPTIONS-preflight + unlocked-session check for _agent_authed and
# _kb_route below. Returns (sess, None) or (None, error_response) - callers
# just return the error_response as-is.
def _require_unlocked_session(error_fn):
    if request.method == 'OPTIONS':
        return None, Response('', 204, headers={**CORS_HEADERS, **SECURITY_HEADERS})
    sess = _agent_session_or_401()
    if not sess:
        return None, error_fn('Session expired - please log in again.', 401)
    return sess, None

def _agent_authed(fn):
    """Decorator for /agent/* endpoints that need an unlocked session:
    handles the OPTIONS preflight and the 401 check that every one of
    them repeated, then calls fn with the session dict as first arg."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        sess, err = _require_unlocked_session(_agent_error)
        if err: return err
        # Model calls have a separate, capability-checked dispatcher.
        # Require positive manual context on the pre-existing action routes.
        if request.path.startswith(('/agent/git/', '/agent/file/', '/agent/dir/', '/agent/search/',
                                    '/agent/tree/', '/agent/move/', '/agent/copy/', '/agent/exec/',
                                    '/agent/checkpoint/')) and (request.headers.get('X-Agent-Context') != 'manual' or
                                                               request.headers.get('X-Agent-Run') is not None):
            return _agent_error('Manual action context required.', 403)
        return fn(sess, *args, **kwargs)
    return wrapper

# /agent/session/unlock - hand the server a per-account agent key, once
# after login (see accounts.js unlockAgentSession()). Derived from a
# dedicated salt, independent of the config/providers/chats key.
@app.route('/agent/session/unlock', methods=['POST', 'OPTIONS'])
def agent_session_unlock():
    if request.method == 'OPTIONS':
        return Response('', 204, headers={**CORS_HEADERS, **SECURITY_HEADERS})
    try: body = request.get_json(force=True, silent=True) or {}
    except Exception: body = {}
    account_id = body.get('accountId')
    key_b64 = body.get('key')
    if not _valid_id(account_id) or not key_b64:
        return _agent_error('Invalid request.', 400)
    try:
        key_bytes = base64.b64decode(key_b64)
        if len(key_bytes) != 32:
            raise ValueError('bad key length')
    except Exception:
        return _agent_error('Invalid key.', 400)
    sess = {'accountId': account_id, 'key': key_bytes, 'ts': time.time()}
    token = os.urandom(24).hex()
    with _agent_session_lock:
        try:
            data = _load_agent_registry(sess)
            _load_kb_registry(sess)
            _load_encrypted_registry(sess, 'chatgpt_connections', 'connections')
        except Exception:
            return _agent_error('Could not unlock account registries.', 400)
        _agent_sessions[token] = sess
    return _agent_ok({'token': token, 'projects': data['projects']})

# /agent/session/rekey - password change: re-encrypts the server's own
# already-decrypted registry (never a client-supplied one) under the new
# key, requiring a still-valid old session.
@app.route('/agent/session/rekey', methods=['POST', 'OPTIONS'])
@_agent_authed
def agent_session_rekey(old_sess):
    try: body = request.get_json(force=True, silent=True) or {}
    except Exception: body = {}
    new_key_b64 = body.get('newKey')
    if not new_key_b64:
        return _agent_error('Invalid request.', 400)
    try:
        new_key_bytes = base64.b64decode(new_key_b64)
        if len(new_key_bytes) != 32:
            raise ValueError('bad key length')
    except Exception:
        return _agent_error('Invalid key.', 400)
    new_token = os.urandom(24).hex()
    with _store_lock:
        if old_sess.get('retired'):
            return _agent_error('Session expired.', 401)
        new_sess = {'accountId': old_sess['accountId'], 'key': new_key_bytes, 'ts': time.time()}
        try:
            registry = _rekey_registries(old_sess, new_sess)
        except Exception:
            return _agent_error('Could not re-encrypt account data.', 409)
        _invalidate_account_sessions(old_sess['accountId'])
        _agent_sessions[new_token] = new_sess
    return _agent_ok({'token': new_token, 'projects': registry['projects']})

# /agent/session/lock - explicit logout for the agent session
@app.route('/agent/session/lock', methods=['POST', 'OPTIONS'])
def agent_session_lock():
    if request.method == 'OPTIONS':
        return Response('', 204, headers={**CORS_HEADERS, **SECURITY_HEADERS})
    token = request.headers.get('X-Agent-Session', '')
    with _agent_session_lock:
        _drop_session(token)
    return _agent_ok()

# /agent/browse - list real OS folders, for the project folder picker
def _list_subdirs(path):
    names = []
    try:
        with os.scandir(path) as it:
            for e in it:
                try:
                    if e.is_dir(follow_symlinks=False) and not e.name.startswith('.'):
                        names.append(e.name)
                except OSError:
                    continue
    except OSError:
        return None
    return sorted(names, key=str.lower)

def _list_files(path):
    """Lists files directly inside `path` whose extension the KB indexer
    can handle (KB_SUPPORTED_EXT, defined further below in the KB section -
    looked up at call time, so this forward reference is fine: by the time
    a request actually runs, the whole module has finished loading). Used
    by the KB "add individual files" picker (files=1 on /agent/browse)."""
    out = []
    try:
        with os.scandir(path) as it:
            for e in it:
                try:
                    if not e.is_file(follow_symlinks=False) or e.name.startswith('.'):
                        continue
                    ext = os.path.splitext(e.name)[1].lower()
                    if ext not in KB_SUPPORTED_EXT:
                        continue
                    try:
                        if e.stat().st_size > MAX_KB_FILE_SIZE:
                            continue
                    except OSError:
                        continue
                    out.append(e.name)
                except OSError:
                    continue
    except OSError:
        return None
    return sorted(out, key=str.lower)

@app.route('/agent/browse', methods=['GET', 'OPTIONS'])
def agent_browse():
    if request.method == 'OPTIONS':
        return Response('', 204, headers={**CORS_HEADERS, **SECURITY_HEADERS})
    raw = (request.args.get('path') or '').strip()
    want_files = (request.args.get('files') or '') == '1'
    target = os.path.realpath(raw) if raw else os.path.realpath(os.path.expanduser('~'))
    if not os.path.isdir(target):
        return _agent_error('Folder not found or not accessible.', 404)
    names = _list_subdirs(target)
    if names is None:
        return _agent_error('No access to this folder.', 403)
    parent = os.path.dirname(target)
    if parent == target or not os.path.isdir(parent):
        parent = None
    shortcuts = [{'label': 'Home', 'path': os.path.realpath(os.path.expanduser('~'))}]
    if os.name == 'nt':
        import string
        for letter in string.ascii_uppercase:
            drive = f'{letter}:\\'
            if os.path.exists(drive):
                shortcuts.append({'label': drive, 'path': os.path.realpath(drive)})
    else:
        shortcuts.append({'label': '/', 'path': '/'})
    out = {
        'path': target,
        'parent': parent,
        'entries': [{'name': n, 'path': os.path.join(target, n)} for n in names],
        'shortcuts': shortcuts,
    }
    if want_files:
        file_names = _list_files(target)
        out['files'] = [{'name': n, 'path': os.path.join(target, n)} for n in (file_names or [])]
    return _agent_ok(out)

# Resolves+validates a raw folder path for project registration/re-pointing:
# realpath it, reject Git metadata paths, optionally create it, and check it
# exists and isn't another blocked root. Returns (target, None) or an error.
def _resolve_project_folder(raw_path, create):
    if not raw_path:
        return None, _agent_error('Please provide a folder path.')
    target = os.path.realpath(raw_path)
    if _path_has_git_component(target):
        return None, _agent_error('A Git metadata folder cannot be used as an agent project.', 403)
    if create and not os.path.isdir(target):
        try:
            os.makedirs(target, exist_ok=True)
        except OSError as e:
            return None, _agent_error(f'Could not create folder: {e}')
    if not os.path.isdir(target):
        return None, _agent_error('Folder not found.', 404)
    if _is_blocked_root(target):
        return None, _agent_error('This folder is not allowed for security reasons (drive/system root or the app\'s own folder).', 403)
    return target, None

# /agent/projects - list / register project folders
@app.route('/agent/projects', methods=['GET', 'POST', 'OPTIONS'])
@_agent_authed
def agent_projects(sess):
    if request.method == 'GET':
        registry = _load_agent_registry(sess)
        projects = []
        for p in registry['projects']:
            target = os.path.realpath(p.get('path') or '')
            projects.append({
                'id': p.get('id'), 'name': p.get('name'), 'path': target,
                'missing': not (os.path.isdir(target) and not _is_blocked_root(target)
                                and not _path_has_git_component(target)),
                'shell': bool(p.get('shell')),
                'checkpoints': bool(p.get('checkpoints')),
            })
        return _agent_ok({'projects': projects})

    # POST - register an existing (or newly created) real folder as a project
    try: body = request.get_json(force=True, silent=True) or {}
    except Exception: body = {}
    name = (body.get('name') or '').strip()
    raw_path = (body.get('path') or '').strip()
    create = bool(body.get('create'))
    if not name or len(name) > 64:
        return _agent_error('Invalid project name (1-64 characters).')
    target, err = _resolve_project_folder(raw_path, create)
    if err: return err
    with _store_lock:
        registry = _load_agent_registry(sess)
        if any(os.path.realpath(p.get('path') or '') == target for p in registry['projects']):
            return _agent_error('This folder is already registered as a project.', 409)
        pid = 'p_' + os.urandom(10).hex()
        # Shell execution is OFF by default for every new project - it's an
        # explicit, separate opt-in per project (see /agent/projects/<id>/shell).
        registry['projects'].append({'id': pid, 'name': name, 'path': target, 'shell': False})
        _save_agent_registry(sess, registry)
    return _agent_ok({'id': pid, 'name': name, 'path': target})

# Git checkpoints/history: best-effort local Git operations for a project.
# With checkpoints enabled, the frontend calls POST /agent/checkpoint/<id>
# before mutating agent tools; this commits what the project-root repository
# stages. Enabling also attempts an immediate baseline checkpoint. The history
# UI additionally supports restore/discard, squash, tags/notes, export and
# garbage collection (see the /agent/git routes below). These managed routes
# do not contact remotes or push/pull/fetch. Shell execution is a separate,
# explicit opt-in and runs arbitrary commands as the proxy's OS user; it is
# not constrained by the path checks below. Git failures are best-effort and
# do not block the agent's mutation.
_git_available_cache = None

def _git_available():
    global _git_available_cache
    if _git_available_cache is None:
        _git_available_cache = shutil.which('git') is not None
    return _git_available_cache

def _has_checkpoint_repo_dir(pdir):
    """Only treat a .git directory at this project root as its history.
    This avoids Git's parent-directory discovery and excludes .git pointer
    files used by linked worktrees/submodules, which the history routes do
    not support."""
    return os.path.isdir(os.path.join(pdir, '.git'))

def _git_checkpoint(pdir, message):
    """Stages the project-root repository's changes and commits them as a
    checkpoint. Nested repository contents are not recursively included.
    Never raises; returns a small status dict the frontend can ignore or
    surface to the user."""
    if not _git_available():
        return {'ok': False, 'reason': 'git-not-installed'}
    import subprocess as _sp
    try:
        git_path = os.path.join(pdir, '.git')
        if os.path.isfile(git_path):
            # Linked worktrees/submodules store a gitdir pointer in this
            # file. The history API expects a repository-local .git dir;
            # do not run git init/config against the linked repository.
            return {'ok': False, 'reason': 'linked-worktree-unsupported'}
        if not _has_checkpoint_repo_dir(pdir):
            _sp.run(['git', 'init', '-q'], cwd=pdir, check=True, capture_output=True, timeout=15)
            # Local-only identity, scoped to this repo - never touches the
            # user's own global git config.
            _sp.run(['git', 'config', 'user.email', 'agent@kiconnect.local'], cwd=pdir, capture_output=True, timeout=10)
            _sp.run(['git', 'config', 'user.name', 'KI Connect Agent'], cwd=pdir, capture_output=True, timeout=10)
        _sp.run(['git', 'add', '-A'], cwd=pdir, check=True, capture_output=True, timeout=30)
        # Nothing staged -> nothing changed since the last checkpoint (or
        # the very first call on an already-clean folder); not an error.
        diff = _sp.run(['git', 'diff', '--cached', '--quiet'], cwd=pdir, timeout=30)
        if diff.returncode == 0:
            return {'ok': True, 'committed': False}
        commit = _sp.run(['git', 'commit', '-q', '-m', message or 'Agent checkpoint'],
                          cwd=pdir, capture_output=True, timeout=30, encoding='utf-8', errors='replace')
        if commit.returncode != 0:
            return {'ok': False, 'reason': (commit.stderr or 'commit failed')[:200]}
        # `--auto` is a near-instant no-op below git's own threshold, cheap
        # to call every checkpoint. Not the same as the 🧹 button's forced
        # `--aggressive --prune=now` (agent_git_gc() below) - that would be
        # too expensive to run unconditionally here.
        try:
            _sp.run(['git', 'gc', '--auto', '-q'], cwd=pdir, capture_output=True, timeout=60)
        except Exception:
            pass
        return {'ok': True, 'committed': True}
    except Exception as e:
        return {'ok': False, 'reason': str(e)[:200]}

# /agent/projects/<id>/checkpoints - enable/disable git checkpoints. Off by
# default (same opt-in pattern as shell execution below). Enabling takes an
# immediate baseline checkpoint so today's on-disk state is captured right
# away, rather than waiting for the first mutating tool call.
@app.route('/agent/projects/<pid>/checkpoints', methods=['PUT', 'OPTIONS'])
@_agent_authed
def agent_set_checkpoints(sess, pid):
    try: body = request.get_json(force=True, silent=True) or {}
    except Exception: body = {}
    enabled = bool(body.get('enabled'))
    with _store_lock:
        registry = _load_agent_registry(sess)
        entry = next((p for p in registry['projects'] if p.get('id') == pid), None)
        if not entry:
            return _agent_error('Project not found.', 404)
        if enabled and not entry.get('checkpoints'):
            revoke_project(_agent_sessions, sess['accountId'], pid)
        entry['checkpoints'] = enabled
        _save_agent_registry(sess, registry)
    result = {'id': pid, 'checkpoints': enabled, 'gitAvailable': _git_available()}
    if enabled:
        pdir = _project_root_for_id(pid, sess)
        if pdir:
            result['initial'] = _git_checkpoint(pdir, 'Initial checkpoint (checkpoints enabled)')
    return _agent_ok(result)

# /agent/checkpoint/<id> - stage+commit current changes, called right
# before a mutating tool executes. Re-checks the 'checkpoints' flag
# server-side rather than trusting the caller (same as shell below).
@app.route('/agent/checkpoint/<pid>', methods=['POST', 'OPTIONS'])
@_agent_authed
def agent_checkpoint(sess, pid):
    registry = _load_agent_registry(sess)
    entry = next((p for p in registry['projects'] if p.get('id') == pid), None)
    if not entry:
        return _agent_error('Project not found.', 404)
    if not entry.get('checkpoints'):
        return _agent_error('Checkpoints are not enabled for this project.', 403)
    pdir = _project_root_for_id(pid, sess)
    if not pdir:
        return _agent_error('Project folder not found - was it moved or deleted?', 404)
    try: body = request.get_json(force=True, silent=True) or {}
    except Exception: body = {}
    message = (body.get('message') or 'Agent checkpoint').strip()[:200] or 'Agent checkpoint'
    return _agent_ok(_git_checkpoint(pdir, message))

# ── Git history / restore ─────────────────────────────────────────────
# Read-only browsing (log/commit/file-at/deleted) plus one write op
# (restore), scoped to a project's own repo via the same confinement every
# /agent/* file endpoint uses. Restore does not run `git reset --hard` or
# rewrite existing commits: it checks out old content and attempts a new
# checkpoint commit. If that commit fails, the response reports the failure
# and the restored state is not guaranteed to be undoable from this history.

def _run_git(pdir, args, timeout=30, text=True):
    import subprocess as _sp
    # Explicit UTF-8 (git's own output encoding) instead of bare text=True:
    # on Windows that falls back to the system codepage, which can't decode
    # accents/emoji in commit messages and silently leaves res.stdout as
    # None instead of raising - crashing every caller. errors='replace'
    # guarantees a string either way.
    if text:
        return _sp.run(['git'] + args, cwd=pdir, capture_output=True, timeout=timeout, encoding='utf-8', errors='replace')
    return _sp.run(['git'] + args, cwd=pdir, capture_output=True, timeout=timeout)

def _require_git_ref(raw):
    raw = (raw or '').strip()
    if not _SAFE_GIT_REF_RE.match(raw):
        return None
    return raw

# %b (body) included so the "Run: <id>" trailer (appended by
# checkpointMessage() in agent.js) can be parsed back out, letting the
# 🕘 modal group a turn's checkpoints. %N (notes, from our own
# refs/notes/agent-notes - see _AGENT_NOTES_REF) carries a user-added
# comment/rename, kept as a note rather than editing the commit message
# itself so hashes never change (restore/deleted/milestone all reference
# checkpoints by hash - see module comment above _run_git).
_GIT_LOG_FORMAT = '--pretty=format:%x01%H%x02%h%x02%ci%x02%s%x03%b%x04%N'

def _parse_git_log_output(stdout):
    """Shared parser for the %x01-delimited log format above. Used by both
    the log listing and the history search below."""
    commits = []
    for line in stdout.split('\x01'):
        line = line.strip('\n')
        if not line:
            continue
        parts = line.split('\x02', 3)
        if len(parts) != 4:
            continue
        full_hash, short_hash, date, rest = parts
        rest, _, note = rest.partition('\x04')
        subject, _, body = rest.partition('\x03')
        run_match = re.search(r'^Run:\s*(\S+)\s*$', body, re.MULTILINE)
        commit = {'hash': full_hash, 'shortHash': short_hash, 'date': date, 'message': subject}
        if run_match:
            commit['runId'] = run_match.group(1)
        note = note.strip('\n')
        if note:
            commit['note'] = note
        commits.append(commit)
    return commits

def _git_log_args(limit, scope_path=None, extra=None):
    args = ['log', f'-{limit}', f'--notes={_AGENT_NOTES_REF}', _GIT_LOG_FORMAT, '--date=iso']
    if extra:
        args += extra
    if scope_path:
        args += ['--', scope_path]
    return args

# /agent/git/<id>/log - checkpoint history, newest first. Optional
# ?path= to only show commits touching one file; ?limit= (default 200,
# capped 500).
@app.route('/agent/git/<pid>/log', methods=['GET', 'OPTIONS'])
@_agent_authed
def agent_git_log(sess, pid):
    pdir = _project_root_for_id(pid, sess)
    if not pdir:
        return _agent_error('Project folder not found - was it moved or deleted?', 404)
    if not _git_available():
        return _agent_error('git is not installed on this machine.', 400)
    if not _has_checkpoint_repo_dir(pdir):
        return _agent_ok({'commits': []})
    try:
        limit = min(max(int(request.args.get('limit', 200)), 1), 500)
    except (TypeError, ValueError):
        limit = 200
    scope = (request.args.get('path') or '').strip()
    rel = None
    if scope:
        resolved = _safe_rel_path(pdir, scope)
        if not resolved:
            return _agent_error(f'Invalid path "{scope}".')
        rel = os.path.relpath(resolved, pdir).replace(os.sep, '/')
    res = _run_git(pdir, _git_log_args(limit, rel))
    if res.returncode != 0:
        # Empty repo (no commits yet) exits non-zero; anything else is a
        # genuine failure worth surfacing.
        if 'does not have any commits' in (res.stderr or '') or 'unknown revision' in (res.stderr or ''):
            return _agent_ok({'commits': []})
        return _agent_error((res.stderr or 'git log failed')[:300])
    return _agent_ok({'commits': _parse_git_log_output(res.stdout)})

# /agent/git/<id>/search?q=&mode=message|content - find checkpoints by
# commit-message text (default) or by content added/removed in the diff
# (mode=content, git's "pickaxe" search). Same response shape as /log so
# the frontend can reuse its rendering.
@app.route('/agent/git/<pid>/search', methods=['GET', 'OPTIONS'])
@_agent_authed
def agent_git_search(sess, pid):
    pdir = _project_root_for_id(pid, sess)
    if not pdir:
        return _agent_error('Project folder not found - was it moved or deleted?', 404)
    if not _git_available() or not _has_checkpoint_repo_dir(pdir):
        return _agent_ok({'commits': []})
    q = (request.args.get('q') or '').strip()
    if not q:
        return _agent_error('Search term is required.')
    if len(q) > 200:
        return _agent_error('Search term is too long.')
    mode = request.args.get('mode') or 'message'
    try:
        limit = min(max(int(request.args.get('limit', 200)), 1), 500)
    except (TypeError, ValueError):
        limit = 200
    if mode == 'content':
        extra = [f'-S{q}']
        if request.args.get('regex'):
            extra.append('--pickaxe-regex')
    else:
        extra = ['--grep', q, '-i']
    res = _run_git(pdir, _git_log_args(limit, extra=extra))
    if res.returncode != 0:
        return _agent_error((res.stderr or 'search failed')[:300])
    return _agent_ok({'commits': _parse_git_log_output(res.stdout)})

# /agent/git/<id>/commit/<hash> - which files a checkpoint touched, and how
# (Added/Modified/Deleted/Renamed), for the "expand a checkpoint" view.
@app.route('/agent/git/<pid>/commit/<hash_>', methods=['GET', 'OPTIONS'])
@_agent_authed
def agent_git_commit(sess, pid, hash_):
    pdir = _project_root_for_id(pid, sess)
    if not pdir:
        return _agent_error('Project folder not found - was it moved or deleted?', 404)
    if not _has_checkpoint_repo_dir(pdir):
        return _agent_error('This project has no checkpoint history yet.', 400)
    ref = _require_git_ref(hash_)
    if not ref:
        return _agent_error('Invalid commit reference.')
    res = _run_git(pdir, ['show', '--pretty=format:%H%x02%ci%x02%s', '--name-status', ref])
    if res.returncode != 0:
        return _agent_error(f'Commit not found: {(res.stderr or "")[:200]}', 404)
    lines = res.stdout.splitlines()
    if not lines:
        return _agent_error('Commit not found.', 404)
    full_hash, date, subject = (lines[0].split('\x02', 2) + ['', '', ''])[:3]
    files = []
    STATUS_NAMES = {'A': 'added', 'M': 'modified', 'D': 'deleted'}
    for line in lines[1:]:
        if not line.strip():
            continue
        cols = line.split('\t')
        code = cols[0]
        if code.startswith('R'):  # rename, e.g. "R100\told\tnew"
            if len(cols) >= 3:
                files.append({'path': cols[2], 'oldPath': cols[1], 'status': 'renamed'})
            continue
        if len(cols) < 2:
            continue
        files.append({'path': cols[1], 'status': STATUS_NAMES.get(code[:1], code)})
    return _agent_ok({'hash': full_hash, 'date': date, 'message': subject, 'files': files})

# /agent/git/<id>/file-at?hash=&path= - a file's content as of a given
# checkpoint, for previewing before restore. hash may be "<sha>~1" (right
# before that commit), used for restoring deleted files.
@app.route('/agent/git/<pid>/file-at', methods=['GET', 'OPTIONS'])
@_agent_authed
def agent_git_file_at(sess, pid):
    pdir = _project_root_for_id(pid, sess)
    if not pdir:
        return _agent_error('Project folder not found - was it moved or deleted?', 404)
    if not _has_checkpoint_repo_dir(pdir):
        return _agent_error('This project has no checkpoint history yet.', 400)
    ref = _require_git_ref(request.args.get('hash'))
    if not ref:
        return _agent_error('Invalid commit reference.')
    rel_in = (request.args.get('path') or '').strip()
    resolved = _safe_rel_path(pdir, rel_in)
    if not resolved:
        return _agent_error(f'Invalid path "{rel_in}".')
    rel = os.path.relpath(resolved, pdir).replace(os.sep, '/')
    res = _run_git(pdir, ['show', f'{ref}:{rel}'], text=False)
    if res.returncode != 0:
        return _agent_error('That file did not exist at this checkpoint.', 404)
    try:
        content = res.stdout.decode('utf-8')
        return _agent_ok({'path': rel, 'hash': ref, 'content': content, 'binary': False})
    except UnicodeDecodeError:
        return _agent_ok({'path': rel, 'hash': ref, 'content_b64': base64.b64encode(res.stdout).decode('ascii'), 'binary': True})

# /agent/git/<id>/deleted - files deleted and still missing (recreated
# files excluded), newest first. Each entry carries restoreHash =
# "<delete-commit>~1" to bring it back via restore.
@app.route('/agent/git/<pid>/deleted', methods=['GET', 'OPTIONS'])
@_agent_authed
def agent_git_deleted(sess, pid):
    pdir = _project_root_for_id(pid, sess)
    if not pdir:
        return _agent_error('Project folder not found - was it moved or deleted?', 404)
    if not _git_available() or not _has_checkpoint_repo_dir(pdir):
        return _agent_ok({'files': []})
    res = _run_git(pdir, ['log', '--diff-filter=D', '--name-status', '--pretty=format:%x01%H%x02%ci'])
    if res.returncode != 0:
        return _agent_ok({'files': []})
    seen = {}
    cur_hash, cur_date = None, None
    for line in res.stdout.split('\n'):
        if line.startswith('\x01'):
            cur_hash, cur_date = line[1:].split('\x02', 1)
        elif line.startswith('D\t'):
            path = line[2:]
            if path not in seen:  # log is newest-first, so first hit = most recent deletion
                seen[path] = {'deleteCommit': cur_hash, 'deletedAt': cur_date}
    out = []
    for path, info in seen.items():
        if os.path.exists(os.path.join(pdir, path)):
            continue  # recreated since - not "deleted" from the user's POV anymore
        out.append({'path': path, 'deletedAt': info['deletedAt'], 'restoreHash': f"{info['deleteCommit']}~1"})
    out.sort(key=lambda r: r['deletedAt'], reverse=True)
    return _agent_ok({'files': out})

# /agent/git/<id>/restore - bring back an old checkpoint's content. With
# `paths`, restores just those files/folders (recreates deleted ones too);
# without, restores the ENTIRE project (removes anything that didn't exist
# yet at `hash`, except Git-ignored files and nested Git repositories or
# linked worktrees). It attempts a fresh checkpoint afterward; if that Git
# operation fails, the restore may not be undoable through this history.
@app.route('/agent/git/<pid>/restore', methods=['POST', 'OPTIONS'])
@_agent_authed
def agent_git_restore(sess, pid):
    registry = _load_agent_registry(sess)
    entry = next((p for p in registry['projects'] if p.get('id') == pid), None)
    if not entry:
        return _agent_error('Project not found.', 404)
    pdir = _project_root_for_id(pid, sess)
    if not pdir:
        return _agent_error('Project folder not found - was it moved or deleted?', 404)
    if not _has_checkpoint_repo_dir(pdir):
        return _agent_error('This project has no checkpoint history yet.', 400)
    try: body = request.get_json(force=True, silent=True) or {}
    except Exception: body = {}
    ref = _require_git_ref(body.get('hash'))
    if not ref:
        return _agent_error('Invalid commit reference.')
    raw_paths = body.get('paths')

    if 'paths' in body:  # Only an omitted paths field means whole project.
        if not isinstance(raw_paths, list) or not raw_paths:
            return _agent_error('paths must be a non-empty array.')
        rels = []
        for p in raw_paths:
            resolved = _safe_rel_path(pdir, p)
            if not resolved or resolved == pdir:
                return _agent_error(f'Invalid path "{p}".')
            rels.append(os.path.relpath(resolved, pdir).replace(os.sep, '/'))
        checkout = _run_git(pdir, ['--literal-pathspecs', 'checkout', ref, '--'] + rels)
        if checkout.returncode != 0:
            return _agent_error(f'Restore failed: {(checkout.stderr or "")[:300]}')
        label = rels[0] if len(rels) == 1 else f'{len(rels)} files'
        cp = _git_checkpoint(pdir, f'Restored {label} from {ref[:12]}')
        return _agent_ok({'restored': rels, 'checkpoint': cp})

    # ── whole-project restore ──
    # Use raw NUL-delimited paths both ways. Git's line format quotes
    # non-ASCII and control characters, making tracked paths look absent.
    tree = _run_git(pdir, ['ls-tree', '-r', '-z', '--name-only', ref], text=False)
    if tree.returncode != 0:
        return _agent_error('Unknown checkpoint: ' + tree.stderr[:200].decode('utf-8', 'replace'), 404)
    target_files = {os.path.normcase(os.fsdecode(path)) for path in tree.stdout.split(b'\0') if path}
    checkout = _run_git(pdir, ['checkout', ref, '--', '.'])
    if checkout.returncode != 0:
        return _agent_error(f'Restore failed: {(checkout.stderr or "")[:300]}')
    # Remove anything present now that didn't exist in the target snapshot
    # (checkout only ever adds/updates paths that ARE in <ref>'s tree).
    # Candidates first, then filter out anything .gitignore'd (vendor
    # folders, local .env, etc.) via one batched `git check-ignore` call -
    # those are intentionally untracked at EVERY commit, so without this
    # they'd be wiped out by any whole-project restore regardless of
    # target ref. `discard` already gets this right via `git clean -fd`
    # (no -x), which likewise leaves ignored files alone.
    candidates = []
    protected_git_roots = set()
    for root, dirs, files in os.walk(pdir):
        root_rel = os.path.relpath(root, pdir).replace('\\', '/')
        is_project_root = root_rel == '.'
        has_git_dir = any(_is_git_component(d) for d in dirs)
        has_git_file = any(_is_git_component(fname) for fname in files)
        # A nested repository uses either a .git directory or a .git pointer
        # file. Preserve its entire checkout; the project's own root .git
        # directory is metadata and is simply omitted from traversal.
        if not is_project_root and (has_git_dir or has_git_file):
            protected_git_roots.add(root_rel)
            dirs[:] = []
            continue
        # Git treats .git as metadata on Windows too, even if its on-disk
        # spelling is .GIT. Never let a whole-project restore walk into it.
        dirs[:] = [d for d in dirs if not _is_git_component(d)]
        for fname in files:
            full = os.path.join(root, fname)
            rel = os.path.relpath(full, pdir).replace(os.sep, '/')
            if os.path.normcase(rel) not in target_files:
                candidates.append((full, rel))
    ignored = set()
    if candidates:
        # _run_git has no stdin support, so call check-ignore directly.
        import subprocess as _sp
        try:
            check = _sp.run(['git', 'check-ignore', '-z', '--stdin'], cwd=pdir, capture_output=True,
                            timeout=30, input=b''.join(os.fsencode(rel) + b'\0' for _, rel in candidates))
            if check.returncode not in (0, 1):
                return _agent_error('Could not verify ignored files. Cleanup cancelled.', 500)
            ignored = {os.fsdecode(path) for path in check.stdout.split(b'\0') if path}
        except (OSError, _sp.TimeoutExpired):
            return _agent_error('Could not verify ignored files. Cleanup cancelled.', 500)
    removed = []
    for full, rel in candidates:
        if rel in ignored:
            continue
        try:
            os.remove(full)
            removed.append(rel)
        except OSError:
            pass
    # Clean up now-empty directories left behind by the removals above.
    for root, dirs, files in os.walk(pdir, topdown=False):
        rel_root = os.path.relpath(root, pdir).replace('\\', '/')
        if root == pdir or any(_is_git_component(part) for part in rel_root.split('/')):
            continue
        rel_key = rel_root.casefold()
        if any(rel_key == git_root.casefold() or rel_key.startswith(git_root.casefold() + '/')
               for git_root in protected_git_roots):
            continue
        try:
            if not os.listdir(root):
                os.rmdir(root)
        except OSError:
            pass
    cp = _git_checkpoint(pdir, f'Restored entire project to {ref[:12]}')
    return _agent_ok({'restoredTo': ref, 'removed': removed, 'checkpoint': cp})

def _dir_size(pdir):
    """Recursive byte size of a directory (used for .git before/after gc)."""
    total = 0
    for root, dirs, files in os.walk(pdir):
        for fname in files:
            try:
                total += os.path.getsize(os.path.join(root, fname))
            except OSError:
                pass
    return total

# /agent/git/<id>/gc - forces a full `git gc --aggressive --prune=now`
# repack, the on-demand counterpart to the lightweight `--auto` that already
# runs after commits. Reachable commits are unchanged, but unreachable
# objects (including commits no longer kept by refs/reflogs) can be
# permanently removed. Reports before/after .git size (a very small repo can
# occasionally grow slightly from packfile overhead - expected, not a bug).
@app.route('/agent/git/<pid>/gc', methods=['POST', 'OPTIONS'])
@_agent_authed
def agent_git_gc(sess, pid):
    pdir = _project_root_for_id(pid, sess)
    if not pdir:
        return _agent_error('Project folder not found - was it moved or deleted?', 404)
    if not _git_available():
        return _agent_error('git is not installed on this machine.', 400)
    git_dir = os.path.join(pdir, '.git')
    if not _has_checkpoint_repo_dir(pdir):
        return _agent_error('This project has no checkpoint history yet.', 400)
    before = _dir_size(git_dir)
    res = _run_git(pdir, ['gc', '--aggressive', '--prune=now'], timeout=120)
    if res.returncode != 0:
        return _agent_error(f'git gc failed: {(res.stderr or "")[:300]}')
    after = _dir_size(git_dir)
    return _agent_ok({'before': before, 'after': after})

# /agent/git/<id>/commit - manual, user-triggered checkpoint with a custom
# message. Unlike /agent/checkpoint/<id> (called automatically by agent.js
# before mutating tool calls) this works even when auto-checkpointing is
# OFF for the project, since it's an explicit action the user asked for,
# not something happening silently in the background.
@app.route('/agent/git/<pid>/commit', methods=['POST', 'OPTIONS'])
@_agent_authed
def agent_git_manual_commit(sess, pid):
    pdir = _project_root_for_id(pid, sess)
    if not pdir:
        return _agent_error('Project folder not found - was it moved or deleted?', 404)
    if not _git_available():
        return _agent_error('git is not installed on this machine.', 400)
    try: body = request.get_json(force=True, silent=True) or {}
    except Exception: body = {}
    message = (body.get('message') or 'Manual checkpoint').strip()[:200] or 'Manual checkpoint'
    result = _git_checkpoint(pdir, message)
    if not result.get('ok'):
        if result.get('reason') == 'linked-worktree-unsupported':
            return _agent_error('Linked worktrees and submodules are not supported for checkpoints yet.', 400)
        return _agent_error(result.get('reason') or 'Commit failed.')
    if not result.get('committed'):
        return _agent_ok({**result, 'info': 'Nothing to commit - no changes since the last checkpoint.'})
    return _agent_ok(result)

# /agent/git/<id>/note/<hash> - GET the note attached to a checkpoint
# (empty string if none), PUT/DELETE to set or clear it. Stored as a git
# note (refs/notes/agent-notes), never by editing the commit message or
# amending/rebasing - that would change the commit's hash and break every
# other place a checkpoint is referenced by hash (restore, deleted-files,
# milestones, diff). This is effectively "rename/comment a checkpoint"
# without history rewriting.
@app.route('/agent/git/<pid>/note/<hash_>', methods=['GET', 'PUT', 'DELETE', 'OPTIONS'])
@_agent_authed
def agent_git_note(sess, pid, hash_):
    pdir = _project_root_for_id(pid, sess)
    if not pdir:
        return _agent_error('Project folder not found - was it moved or deleted?', 404)
    if not _has_checkpoint_repo_dir(pdir):
        return _agent_error('This project has no checkpoint history yet.', 400)
    ref = _require_git_ref(hash_)
    if not ref:
        return _agent_error('Invalid commit reference.')
    notes_args = ['notes', f'--ref={_AGENT_NOTES_REF}']
    if request.method == 'GET':
        res = _run_git(pdir, notes_args + ['show', ref])
        note = res.stdout.strip() if res.returncode == 0 else ''
        return _agent_ok({'hash': ref, 'note': note})
    if request.method == 'DELETE':
        _run_git(pdir, notes_args + ['remove', '--ignore-missing', ref])
        return _agent_ok({'hash': ref, 'note': ''})
    try: body = request.get_json(force=True, silent=True) or {}
    except Exception: body = {}
    note = (body.get('note') or '').strip()[:500]
    if not note:
        _run_git(pdir, notes_args + ['remove', '--ignore-missing', ref])
        return _agent_ok({'hash': ref, 'note': ''})
    res = _run_git(pdir, notes_args + ['add', '-f', '-m', note, ref])
    if res.returncode != 0:
        return _agent_error(f'Could not save note: {(res.stderr or "")[:200]}')
    return _agent_ok({'hash': ref, 'note': note})

# /agent/git/<id>/diff?from=&to=&path= - unified diff between two
# checkpoints (optionally scoped to one file). `to` may be omitted to mean
# the current working tree (uncommitted changes since `from`), which also
# covers "diff against the last checkpoint".
@app.route('/agent/git/<pid>/diff', methods=['GET', 'OPTIONS'])
@_agent_authed
def agent_git_diff(sess, pid):
    pdir = _project_root_for_id(pid, sess)
    if not pdir:
        return _agent_error('Project folder not found - was it moved or deleted?', 404)
    if not _has_checkpoint_repo_dir(pdir):
        return _agent_error('This project has no checkpoint history yet.', 400)
    from_ref = _require_git_ref(request.args.get('from'))
    if not from_ref:
        return _agent_error('Invalid "from" commit reference.')
    to_raw = (request.args.get('to') or '').strip()
    to_ref = None
    if to_raw:
        to_ref = _require_git_ref(to_raw)
        if not to_ref:
            return _agent_error('Invalid "to" commit reference.')
    args = ['diff', from_ref] + ([to_ref] if to_ref else [])
    scope = (request.args.get('path') or '').strip()
    if scope:
        resolved = _safe_rel_path(pdir, scope)
        if not resolved:
            return _agent_error(f'Invalid path "{scope}".')
        rel = os.path.relpath(resolved, pdir).replace(os.sep, '/')
        args += ['--', rel]
    res = _run_git(pdir, args)
    if res.returncode not in (0, 1):  # git diff exits 1 when there ARE differences - not an error
        return _agent_error((res.stderr or 'git diff failed')[:300])
    return _agent_ok({'from': from_ref, 'to': to_ref or 'worktree', 'diff': res.stdout})

# /agent/git/<id>/discard - throws away everything changed since the last
# checkpoint: reverts tracked files to HEAD and removes untracked files/
# dirs that aren't gitignored. Only runs on a repo that already has at
# least one commit; on a brand-new empty repo there's nothing to discard
# to. Reports what was touched so the frontend can show a summary. This
# only ever moves the working tree back to an existing commit - it never
# deletes or rewrites a commit, so it can't destroy checkpoint history.
@app.route('/agent/git/<pid>/discard', methods=['POST', 'OPTIONS'])
@_agent_authed
def agent_git_discard(sess, pid):
    pdir = _project_root_for_id(pid, sess)
    if not pdir:
        return _agent_error('Project folder not found - was it moved or deleted?', 404)
    if not _git_available() or not _has_checkpoint_repo_dir(pdir):
        return _agent_error('This project has no checkpoint history yet.', 400)
    head = _run_git(pdir, ['rev-parse', 'HEAD'])
    if head.returncode != 0:
        return _agent_error('No checkpoints yet - nothing to discard to.', 400)
    status = _run_git(pdir, ['status', '--porcelain'])
    changed = [l[3:] for l in status.stdout.split('\n') if l.strip()]
    if not changed:
        return _agent_ok({'discarded': [], 'info': 'No changes since the last checkpoint.'})
    reset = _run_git(pdir, ['reset', '--hard', 'HEAD'])
    if reset.returncode != 0:
        return _agent_error(f'Discard failed: {(reset.stderr or "")[:300]}')
    clean = _run_git(pdir, ['clean', '-fd'])
    return _agent_ok({'discarded': changed})

# ── Milestones (pinned checkpoints) ─────────────────────────────────────
# Lightweight tags under refs/tags/ms/<name>, kept in their own namespace
# so they never collide with tags a user might create by hand outside this
# tool. Purely a label on an existing commit - never moves/changes history.

def _milestone_tag(name):
    return _MILESTONE_TAG_PREFIX + name

@app.route('/agent/git/<pid>/milestones', methods=['GET', 'OPTIONS'])
@_agent_authed
def agent_git_milestones(sess, pid):
    pdir = _project_root_for_id(pid, sess)
    if not pdir:
        return _agent_error('Project folder not found - was it moved or deleted?', 404)
    if not _git_available() or not _has_checkpoint_repo_dir(pdir):
        return _agent_ok({'milestones': []})
    # NB: unlike `git log --pretty=format`, `for-each-ref --format` has no
    # %x02-style hex-byte escape - that sequence would print literally as
    # the four characters "%x02" instead of a delimiter byte, so every
    # line would silently fail the len(parts)==3 check below and the list
    # would always come back empty. Splice in a real \x02 from Python.
    res = _run_git(pdir, ['for-each-ref', f'refs/tags/{_MILESTONE_TAG_PREFIX}',
                           '--format=%(objectname)\x02%(refname:short)\x02%(creatordate:iso)'])
    milestones = []
    if res.returncode == 0:
        for line in res.stdout.split('\n'):
            if not line.strip():
                continue
            parts = line.split('\x02')
            if len(parts) != 3:
                continue
            full_hash, tag_ref, date = parts
            name = tag_ref[len(_MILESTONE_TAG_PREFIX):] if tag_ref.startswith(_MILESTONE_TAG_PREFIX) else tag_ref
            milestones.append({'hash': full_hash, 'name': name, 'date': date})
    return _agent_ok({'milestones': milestones})

@app.route('/agent/git/<pid>/milestone', methods=['POST', 'OPTIONS'])
@_agent_authed
def agent_git_add_milestone(sess, pid):
    pdir = _project_root_for_id(pid, sess)
    if not pdir:
        return _agent_error('Project folder not found - was it moved or deleted?', 404)
    if not _git_available() or not _has_checkpoint_repo_dir(pdir):
        return _agent_error('This project has no checkpoint history yet.', 400)
    try: body = request.get_json(force=True, silent=True) or {}
    except Exception: body = {}
    ref = _require_git_ref(body.get('hash'))
    if not ref:
        return _agent_error('Invalid commit reference.')
    name = (body.get('name') or '').strip()
    if not name or not _SAFE_TAG_NAME_RE.match(name):
        return _agent_error('Milestone name must be 1-80 characters: letters, numbers, dot, dash, underscore.')
    res = _run_git(pdir, ['tag', _milestone_tag(name), ref])
    if res.returncode != 0:
        if 'already exists' in (res.stderr or ''):
            return _agent_error(f'A milestone named "{name}" already exists.')
        return _agent_error(f'Could not create milestone: {(res.stderr or "")[:200]}')
    return _agent_ok({'hash': ref, 'name': name})

@app.route('/agent/git/<pid>/milestone/<name>', methods=['DELETE', 'OPTIONS'])
@_agent_authed
def agent_git_remove_milestone(sess, pid, name):
    pdir = _project_root_for_id(pid, sess)
    if not pdir:
        return _agent_error('Project folder not found - was it moved or deleted?', 404)
    if not _has_checkpoint_repo_dir(pdir):
        return _agent_error('This project has no checkpoint history yet.', 400)
    if not _SAFE_TAG_NAME_RE.match(name or ''):
        return _agent_error('Invalid milestone name.')
    res = _run_git(pdir, ['tag', '-d', _milestone_tag(name)])
    if res.returncode != 0:
        return _agent_error(f'Milestone "{name}" not found.', 404)
    return _agent_ok({'name': name, 'removed': True})

# /agent/git/<id>/export?hash= - a checkpoint's full snapshot as a
# downloadable zip (`git archive`), without touching the working tree.
@app.route('/agent/git/<pid>/export', methods=['GET', 'OPTIONS'])
@_agent_authed
def agent_git_export(sess, pid):
    pdir = _project_root_for_id(pid, sess)
    if not pdir:
        return _agent_error('Project folder not found - was it moved or deleted?', 404)
    if not _has_checkpoint_repo_dir(pdir):
        return _agent_error('This project has no checkpoint history yet.', 400)
    ref = _require_git_ref(request.args.get('hash'))
    if not ref:
        return _agent_error('Invalid commit reference.')
    res = _run_git(pdir, ['archive', '--format=zip', ref], timeout=60, text=False)
    if res.returncode != 0:
        return _agent_error(f'Export failed: {(res.stderr or b"").decode("utf-8", "replace")[:200]}', 404)
    fname = f'checkpoint-{ref[:12]}.zip'
    return Response(res.stdout, 200, content_type='application/zip',
                     headers={'Content-Disposition': f'attachment; filename="{fname}"'})

# /agent/git/<id>/squash - collapse a run of consecutive checkpoints ending
# at HEAD into a single commit. Restricted to a HEAD-anchored range (fromHash
# must be an ancestor of HEAD) so nothing else can be referencing the
# commits being rewritten - the one case where rewriting history is safe
# here. Refuses if a milestone tag points into the range (would orphan it).
@app.route('/agent/git/<pid>/squash', methods=['POST', 'OPTIONS'])
@_agent_authed
def agent_git_squash(sess, pid):
    pdir = _project_root_for_id(pid, sess)
    if not pdir:
        return _agent_error('Project folder not found - was it moved or deleted?', 404)
    if not _git_available() or not _has_checkpoint_repo_dir(pdir):
        return _agent_error('This project has no checkpoint history yet.', 400)
    try: body = request.get_json(force=True, silent=True) or {}
    except Exception: body = {}
    from_ref = _require_git_ref(body.get('fromHash'))
    if not from_ref:
        return _agent_error('Invalid "fromHash" commit reference.')
    head = _run_git(pdir, ['rev-parse', 'HEAD'])
    if head.returncode != 0:
        return _agent_error('No checkpoints yet.', 400)
    is_root = _run_git(pdir, ['rev-parse', f'{from_ref}^']).returncode != 0
    anc = _run_git(pdir, ['merge-base', '--is-ancestor', from_ref, 'HEAD'])
    if anc.returncode != 0:
        return _agent_error('That checkpoint is not on the current history.', 400)
    range_spec = 'HEAD' if is_root else f'{from_ref}^..HEAD'
    commits = _run_git(pdir, ['rev-list', '--reverse', range_spec])
    commit_hashes = set(l for l in commits.stdout.split('\n') if l.strip())
    if len(commit_hashes) < 2:
        return _agent_error('Pick a range of at least two checkpoints to squash.')
    tags = _run_git(pdir, ['for-each-ref', f'refs/tags/{_MILESTONE_TAG_PREFIX}', '--format=%(objectname) %(refname:short)'])
    for line in tags.stdout.split('\n'):
        if not line.strip():
            continue
        obj, tag_ref = line.split(' ', 1)
        if obj in commit_hashes:
            pinned = tag_ref[len(_MILESTONE_TAG_PREFIX):]
            return _agent_error(f'Checkpoint range includes pinned milestone "{pinned}" - unpin it first.')
    message = (body.get('message') or '').strip()[:200] or f'Squashed {len(commit_hashes)} checkpoints'
    # `git reset --soft --root` isn't valid (--root only exists for
    # git-rebase). Build the squashed commit directly via commit-tree +
    # update-ref instead: reuses HEAD's tree as-is and only moves the
    # branch pointer, so it works the same whether from_ref is the first
    # commit or not, without touching the working tree/index.
    tree = _run_git(pdir, ['rev-parse', 'HEAD^{tree}'])
    if tree.returncode != 0:
        return _agent_error(f'Squash failed: {(tree.stderr or "")[:300]}')
    tree_hash = tree.stdout.strip()
    commit_tree_args = ['commit-tree', tree_hash, '-m', message]
    if not is_root:
        parent = _run_git(pdir, ['rev-parse', f'{from_ref}^'])
        if parent.returncode != 0:
            return _agent_error(f'Squash failed: {(parent.stderr or "")[:300]}')
        commit_tree_args += ['-p', parent.stdout.strip()]
    new_commit = _run_git(pdir, commit_tree_args)
    if new_commit.returncode != 0:
        return _agent_error(f'Squash failed: {(new_commit.stderr or "")[:300]}')
    new_hash = new_commit.stdout.strip()
    branch = _run_git(pdir, ['symbolic-ref', '-q', '--short', 'HEAD'])
    ref_to_move = f'refs/heads/{branch.stdout.strip()}' if branch.returncode == 0 and branch.stdout.strip() else 'HEAD'
    moved = _run_git(pdir, ['update-ref', ref_to_move, new_hash])
    if moved.returncode != 0:
        return _agent_error(f'Squash failed: {(moved.stderr or "")[:300]}')
    return _agent_ok({'squashed': len(commit_hashes), 'hash': new_hash, 'message': message})

# /agent/projects/<id>/shell - enable/disable shell execution. Its own
# explicit endpoint so enabling is a distinct action, independently
# re-checked server-side by /agent/exec.
@app.route('/agent/projects/<pid>/shell', methods=['PUT', 'OPTIONS'])
@_agent_authed
def agent_set_shell(sess, pid):
    try: body = request.get_json(force=True, silent=True) or {}
    except Exception: body = {}
    enabled = bool(body.get('enabled'))
    with _store_lock:
        registry = _load_agent_registry(sess)
        entry = next((p for p in registry['projects'] if p.get('id') == pid), None)
        if not entry:
            return _agent_error('Project not found.', 404)
        entry['shell'] = enabled
        _save_agent_registry(sess, registry)
    return _agent_ok({'id': pid, 'shell': enabled})

# /agent/projects/<id>/path - change a project's target folder without
# deleting/recreating it. Runs through the same validation as creating a
# new project (existence, 'create' opt-in, blocked-root, no path collision).
@app.route('/agent/projects/<pid>/path', methods=['PUT', 'OPTIONS'])
@_agent_authed
def agent_set_project_path(sess, pid):
    try: body = request.get_json(force=True, silent=True) or {}
    except Exception: body = {}
    raw_path = (body.get('path') or '').strip()
    create = bool(body.get('create'))
    target, err = _resolve_project_folder(raw_path, create)
    if err: return err
    with _store_lock:
        registry = _load_agent_registry(sess)
        entry = next((p for p in registry['projects'] if p.get('id') == pid), None)
        if not entry:
            return _agent_error('Project not found.', 404)
        if any(os.path.realpath(p.get('path') or '') == target for p in registry['projects'] if p.get('id') != pid):
            return _agent_error('This folder is already registered as another project.', 409)
        revoke_project(_agent_sessions, sess['accountId'], pid)
        entry['path'] = target
        _save_agent_registry(sess, registry)
    return _agent_ok({'id': pid, 'path': target})

# /agent/exec/<id> - run a shell command inside the project folder. Off by
# default, gated behind the per-project 'shell' flag.
#
# NOT a hard security boundary (no container/VM) - runs as the same OS user
# as the proxy, confined to the project folder only by convention (cwd);
# `cd ..` or an absolute path can still escape. Best-effort hardening:
#   1. Minimal, secret-free environment.
#   2. POSIX resource limits (CPU/memory/proc/file, no core dumps) via
#      preexec_fn, against fork bombs. Linux/macOS only.
#   3. Own process group (os.setsid) so a timeout kills the whole subtree.
#   4. Best-effort network isolation via `unshare --net` (Linux only,
#      probed once, reported via `networkIsolated` rather than assumed).
MAX_EXEC_OUTPUT = 200_000  # chars, per stream
EXEC_TIMEOUT_SECONDS = 45
SANDBOX_CPU_SECONDS = EXEC_TIMEOUT_SECONDS + 5   # hard CPU ceiling, just above the wall-clock timeout
SANDBOX_MEM_BYTES = 1024 * 1024 * 1024           # 1 GB address space per command
SANDBOX_MAX_PROCS = 64                            # caps fork bombs
SANDBOX_MAX_OPEN_FILES = 256

_unshare_net_available = None  # cached probe result, see _probe_unshare_net()

def _probe_unshare_net():
    """Checks once whether `unshare --user --map-root-user --net` works
    here. Cached for the process lifetime; never raises."""
    global _unshare_net_available
    if _unshare_net_available is not None:
        return _unshare_net_available
    if os.name == 'nt' or not shutil.which('unshare'):
        _unshare_net_available = False
        return False
    try:
        import subprocess as _sp
        probe = _sp.run(
            ['unshare', '--user', '--map-root-user', '--net', '--', 'true'],
            capture_output=True, timeout=5,
        )
        _unshare_net_available = (probe.returncode == 0)
    except Exception:
        _unshare_net_available = False
    return _unshare_net_available

def _sandbox_env():
    """Minimal environment for sandboxed commands - enough for common
    toolchains (node, python, npm, git) without inheriting the proxy's
    own env vars/secrets."""
    keep = ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TERM', 'TMPDIR', 'USER',
            'SHELL', 'NVM_DIR', 'PYTHONIOENCODING', 'SYSTEMROOT', 'APPDATA')
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env.setdefault('PATH', os.environ.get('PATH', '/usr/local/bin:/usr/bin:/bin'))
    return env

def _sandbox_preexec():
    """Runs in the child right after fork(), before exec - POSIX only.
    Detaches into a new process group and applies resource limits
    best-effort (a rejected limit is skipped, not fatal)."""
    try:
        os.setsid()
    except OSError:
        pass
    import resource
    for res, limits in (
        (resource.RLIMIT_CPU,   (SANDBOX_CPU_SECONDS, SANDBOX_CPU_SECONDS)),
        (resource.RLIMIT_AS,    (SANDBOX_MEM_BYTES, SANDBOX_MEM_BYTES)),
        (resource.RLIMIT_NPROC, (SANDBOX_MAX_PROCS, SANDBOX_MAX_PROCS)),
        (resource.RLIMIT_NOFILE,(SANDBOX_MAX_OPEN_FILES, SANDBOX_MAX_OPEN_FILES)),
        (resource.RLIMIT_CORE,  (0, 0)),
    ):
        try:
            resource.setrlimit(res, limits)
        except (ValueError, OSError):
            pass

@app.route('/agent/exec/<pid>', methods=['POST', 'OPTIONS'])
@_agent_authed
def agent_exec(sess, pid):
    registry = _load_agent_registry(sess)
    entry = next((p for p in registry['projects'] if p.get('id') == pid), None)
    if not entry:
        return _agent_error('Project not found.', 404)
    if not entry.get('shell'):
        return _agent_error('Shell commands are not enabled for this project (⚙ Agent Settings).', 403)
    pdir = _project_root_for_id(pid, sess)
    if not pdir:
        return _agent_error('Project folder not found - was it moved or deleted?', 404)

    try: body = request.get_json(force=True, silent=True) or {}
    except Exception: body = {}
    command = (body.get('command') or '').strip()
    if not command:
        return _agent_error('No command provided.')
    cwd = pdir
    if body.get('cwd'):
        resolved = _safe_rel_path(pdir, body['cwd'])
        if not resolved or not os.path.isdir(resolved):
            return _agent_error('Invalid working directory.')
        cwd = resolved

    import subprocess
    use_posix_limits = (os.name != 'nt')
    net_isolated = use_posix_limits and _probe_unshare_net()
    wrapped_command = ('unshare --user --map-root-user --net -- ' + command) if net_isolated else command

    popen_kwargs = dict(
        cwd=cwd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, errors='replace', env=_sandbox_env(),
    )
    if use_posix_limits:
        popen_kwargs['preexec_fn'] = _sandbox_preexec
    else:
        popen_kwargs['creationflags'] = subprocess.CREATE_NEW_PROCESS_GROUP

    try:
        proc = subprocess.Popen(wrapped_command, **popen_kwargs)
    except OSError as e:
        return _agent_error(f'Could not start command: {e}')

    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=EXEC_TIMEOUT_SECONDS)
        exit_code = proc.returncode
    except subprocess.TimeoutExpired:
        timed_out, exit_code = True, None
        try:
            if use_posix_limits:
                os.killpg(proc.pid, signal.SIGKILL)  # kill the whole group we detached into via setsid()
            else:
                proc.kill()
        except OSError:
            pass
        stdout, stderr = proc.communicate()

    truncated = len(stdout) > MAX_EXEC_OUTPUT or len(stderr) > MAX_EXEC_OUTPUT
    return _agent_ok({
        'command': command, 'exitCode': exit_code, 'timedOut': timed_out, 'truncated': truncated,
        'stdout': stdout[:MAX_EXEC_OUTPUT], 'stderr': stderr[:MAX_EXEC_OUTPUT],
        'sandboxed': use_posix_limits, 'networkIsolated': net_isolated,
    })



# Only removes the app's link to the folder - the folder itself is never
# deleted, it's real user-owned data outside the app.
@app.route('/agent/projects/<pid>', methods=['DELETE', 'OPTIONS'])
@_agent_authed
def agent_delete_project(sess, pid):
    with _store_lock:
        registry = _load_agent_registry(sess)
        remaining = [p for p in registry['projects'] if p.get('id') != pid]
        if len(remaining) == len(registry['projects']):
            return _agent_error('Project not found.', 404)
        revoke_project(_agent_sessions, sess['accountId'], pid)
        registry['projects'] = remaining
        _save_agent_registry(sess, registry)
    return _agent_ok()

# /agent/search/<id> - grep-style text search across a project
@app.route('/agent/search/<pid>', methods=['GET', 'OPTIONS'])
@_agent_authed
def agent_search(sess, pid):
    pdir = _project_root_for_id(pid, sess)
    if not pdir:
        return _agent_error('Project folder not found - was it moved or deleted?', 404)
    query = (request.args.get('q') or '').strip()
    if not query:
        return _agent_error('Please provide a search term (q=...).')
    use_regex = request.args.get('regex') == '1'
    case_sensitive = request.args.get('case') == '1'
    scope = (request.args.get('path') or '').strip()
    scope_dir = pdir
    single_file = None  # set below if `path` turns out to name a FILE, not a folder
    note = None
    if scope:
        resolved = _safe_rel_path(pdir, scope)
        if not resolved:
            # Most common cause: model prefixes the project's own folder
            # name onto an already-relative path (paths never include the
            # root's own name).
            return _agent_error(f'Invalid search path "{scope}" - must be a relative path inside the project (no ".." or a leading "/", and not duplicating the project folder\'s own name).')
        if os.path.isfile(resolved):
            # `path` is documented as folder-only, but weaker models
            # sometimes pass a filename instead - degrade gracefully and
            # just search that one file.
            single_file = resolved
            note = f'"{scope}" is a file, not a folder - `path` normally scopes the search to a subfolder. Searched just that one file. Use read_file to read a specific file directly, or omit `path` to search the whole project.'
        elif not os.path.isdir(resolved):
            return _agent_error(f'Invalid search path "{scope}" - no such file or folder in this project.')
        else:
            scope_dir = resolved
    try:
        pattern = re.compile(query if use_regex else re.escape(query), 0 if case_sensitive else re.IGNORECASE)
    except re.error as e:
        return _agent_error(f'Invalid regular expression: {e}')

    MAX_MATCHES, MAX_FILES = 200, 3000
    matches, files_scanned = [], 0
    file_iter = [(os.path.dirname(single_file), [], [os.path.basename(single_file)])] if single_file else os.walk(scope_dir)
    for root, dirs, files in file_iter:
        if not single_file:
            dirs[:] = sorted(d for d in dirs if d not in AGENT_IGNORE_DIRS and not d.startswith('.'))
        if len(matches) >= MAX_MATCHES or files_scanned >= MAX_FILES:
            break
        for fname in sorted(files):
            if len(matches) >= MAX_MATCHES or files_scanned >= MAX_FILES:
                break
            # Linked worktrees use a .git pointer file rather than a
            # directory; keep that metadata out of search results too.
            if _is_git_component(fname):
                continue
            fpath = os.path.join(root, fname)
            try:
                if os.path.getsize(fpath) > MAX_AGENT_FILE_SIZE:
                    continue
            except OSError:
                continue
            files_scanned += 1
            try:
                with open(fpath, 'r', encoding='utf-8') as f:
                    for lineno, line in enumerate(f, 1):
                        if pattern.search(line):
                            rel = os.path.relpath(fpath, pdir).replace('\\', '/')
                            matches.append({'path': rel, 'line': lineno, 'text': line.strip()[:300]})
                            if len(matches) >= MAX_MATCHES:
                                break
            except (UnicodeDecodeError, OSError):
                continue
    result = {
        'query': query, 'matches': matches,
        'filesScanned': files_scanned, 'truncated': len(matches) >= MAX_MATCHES,
    }
    if note:
        result['note'] = note
    return _agent_ok(result)

# /agent/tree/<id> - recursive file listing
@app.route('/agent/tree/<pid>', methods=['GET', 'OPTIONS'])
@_agent_authed
def agent_tree(sess, pid):
    pdir = _project_root_for_id(pid, sess)
    if not pdir:
        return _agent_error('Project folder not found - was it moved or deleted?', 404)
    entries = []
    count = 0
    for root, dirs, files in os.walk(pdir):
        dirs[:] = sorted(d for d in dirs if d not in AGENT_IGNORE_DIRS and not d.startswith('.'))
        rel_root = os.path.relpath(root, pdir)
        for fname in sorted(files):
            if count >= MAX_AGENT_TREE_ENTRIES:
                break
            # Linked worktrees use a .git pointer file rather than a
            # directory; do not expose that metadata in the file listing.
            if _is_git_component(fname):
                continue
            rel = fname if rel_root == '.' else f'{rel_root}/{fname}'
            try:
                size = os.path.getsize(os.path.join(root, fname))
            except OSError:
                size = 0
            entries.append({'path': rel.replace('\\', '/'), 'size': size})
            count += 1
        if count >= MAX_AGENT_TREE_ENTRIES:
            break
    return _agent_ok({'project': pid, 'files': entries, 'truncated': count >= MAX_AGENT_TREE_ENTRIES})

# /agent/file/<id>/<path> - read / write / delete a file
@app.route('/agent/file/<pid>/<path:rel_path>', methods=['GET', 'PUT', 'DELETE', 'OPTIONS'])
@_agent_authed
def agent_file(sess, pid, rel_path):
    pdir = _project_root_for_id(pid, sess)
    if not pdir:
        return _agent_error('Project folder not found - was it moved or deleted?', 404)
    fpath = _safe_rel_path(pdir, rel_path)
    if not fpath:
        return _agent_error('Invalid file path.')

    if request.method in ('GET', 'HEAD'):
        if not os.path.isfile(fpath):
            return _agent_error('File not found.', 404)
        if os.path.getsize(fpath) > MAX_AGENT_FILE_SIZE:
            return _agent_error('File too large (>5 MB).', 413)
        with open(fpath, 'rb') as f:
            raw = f.read()
        try:
            return _agent_ok({'path': rel_path, 'content': raw.decode('utf-8'), 'binary': False})
        except UnicodeDecodeError:
            # Not UTF-8 text (PDF, image, zip, ...) - return raw bytes as
            # base64 so the frontend can do format-specific extraction.
            # `content` stays None for callers only checking `binary`.
            return _agent_ok({'path': rel_path, 'content': None, 'binary': True, 'content_b64': base64.b64encode(raw).decode('ascii')})

    if request.method == 'PUT':
        try: body = request.get_json(force=True, silent=True) or {}
        except Exception: body = {}
        content = body.get('content')
        create_only = bool(body.get('createOnly'))
        if not isinstance(content, str):
            return _agent_error('content must be a string.')
        if len(content.encode('utf-8')) > MAX_AGENT_FILE_SIZE:
            return _agent_error('File too large (>5 MB).', 413)
        with _store_lock:
            if create_only and os.path.exists(fpath):
                return _agent_error('File already exists.', 409)
            os.makedirs(os.path.dirname(fpath), exist_ok=True)
            _atomic_write(fpath, content.encode('utf-8'))
        return _agent_ok({'path': rel_path, 'bytes': len(content.encode('utf-8'))})

    if request.method == 'DELETE':
        with _store_lock:
            if os.path.isfile(fpath):
                os.remove(fpath)
            elif not os.path.exists(fpath):
                return _agent_error('File not found.', 404)
        return _agent_ok({'path': rel_path})

# /agent/dir/<id>/<path> - create / delete a directory
@app.route('/agent/dir/<pid>/<path:rel_path>', methods=['POST', 'DELETE', 'OPTIONS'])
@_agent_authed
def agent_dir(sess, pid, rel_path):
    pdir = _project_root_for_id(pid, sess)
    if not pdir:
        return _agent_error('Project folder not found - was it moved or deleted?', 404)
    dpath = _safe_rel_path(pdir, rel_path)
    if not dpath or dpath == pdir:
        return _agent_error('Invalid folder path.')

    if request.method == 'POST':
        with _store_lock:
            os.makedirs(dpath, exist_ok=True)
        return _agent_ok({'path': rel_path})

    if request.method == 'DELETE':
        import shutil
        if not os.path.isdir(dpath):
            return _agent_error('Folder not found.', 404)
        with _store_lock:
            try:
                shutil.rmtree(dpath)
            except OSError:
                return _agent_error('Folder could not be fully removed.', 500)
        return _agent_ok({'path': rel_path})


# Shared by agent_move/agent_copy: resolves+validates the from/to body
# fields against the project root. Returns (src, dst, rel_from, rel_to,
# None) or (None, None, None, None, error_response).
def _resolve_move_copy_paths(pdir, body):
    rel_from = body.get('from')
    rel_to = body.get('to')
    src = _safe_rel_path(pdir, rel_from) if rel_from else None
    dst = _safe_rel_path(pdir, rel_to) if rel_to else None
    if not src or not dst or src == pdir or dst == pdir:
        return None, None, None, None, _agent_error('Invalid from/to path.')
    # Never clear the source or one of its parents as an overwrite target.
    # The reverse direction would move/copy a directory into itself.
    common = os.path.normcase(os.path.commonpath((src, dst)))
    if common in (os.path.normcase(src), os.path.normcase(dst)):
        return None, None, None, None, _agent_error('Source and destination overlap.')
    if not os.path.exists(src):
        return None, None, None, None, _agent_error('Source not found.', 404)
    return src, dst, rel_from, rel_to, None

# Removes an existing destination before a move/copy, unless the caller
# didn't opt into overwrite (then returns a 409 error_response).
def _clear_destination_if_exists(dst, overwrite):
    if not os.path.exists(dst):
        return None
    if not overwrite:
        return _agent_error('Destination already exists (set overwrite to replace it).', 409)
    with _store_lock:
        if os.path.isdir(dst) and not os.path.islink(dst):
            shutil.rmtree(dst, ignore_errors=True)
        else:
            os.remove(dst)
    return None

# /agent/move/<id> - move/rename a file or folder
# shutil.move (not os.rename) so it also works across directories/filesystems.
@app.route('/agent/move/<pid>', methods=['POST', 'OPTIONS'])
@_agent_authed
def agent_move(sess, pid):
    pdir = _project_root_for_id(pid, sess)
    if not pdir:
        return _agent_error('Project folder not found - was it moved or deleted?', 404)
    try: body = request.get_json(force=True, silent=True) or {}
    except Exception: body = {}
    src, dst, rel_from, rel_to, err = _resolve_move_copy_paths(pdir, body)
    if err: return err
    err = _clear_destination_if_exists(dst, bool(body.get('overwrite')))
    if err: return err
    with _store_lock:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(src, dst)
    return _agent_ok({'from': rel_from, 'to': rel_to})


# /agent/copy/<id> - copy a file or folder, leaving the original. Mirrors
# agent_move above, but copies instead of renaming. Folder copies are
# size-capped so a single call can't balloon disk usage.
MAX_AGENT_COPY_DIR_BYTES = 200 * 1024 * 1024   # 200 MB cap for a folder copy

def _dir_size(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            fp = os.path.join(root, name)
            try:
                if not os.path.islink(fp):
                    total += os.path.getsize(fp)
            except OSError:
                pass
    return total

@app.route('/agent/copy/<pid>', methods=['POST', 'OPTIONS'])
@_agent_authed
def agent_copy(sess, pid):
    pdir = _project_root_for_id(pid, sess)
    if not pdir:
        return _agent_error('Project folder not found - was it moved or deleted?', 404)
    try: body = request.get_json(force=True, silent=True) or {}
    except Exception: body = {}
    src, dst, rel_from, rel_to, err = _resolve_move_copy_paths(pdir, body)
    if err: return err
    if os.path.isdir(src):
        size = _dir_size(src)
        if size > MAX_AGENT_COPY_DIR_BYTES:
            return _agent_error(f'Folder too large to copy ({size // (1024*1024)} MB > {MAX_AGENT_COPY_DIR_BYTES // (1024*1024)} MB limit).', 413)
    else:
        if os.path.getsize(src) > MAX_AGENT_FILE_SIZE:
            return _agent_error('File too large (>5 MB).', 413)
    err = _clear_destination_if_exists(dst, bool(body.get('overwrite')))
    if err: return err
    with _store_lock:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.isdir(src):
            shutil.copytree(src, dst, symlinks=False)
        else:
            shutil.copy2(src, dst)
    return _agent_ok({'from': rel_from, 'to': rel_to})

#  Knowledge-Base API (RAG) - reuses the Agent session above instead of a
#  third independent one: unlocking the project feature also unlocks this.
#
#  Registry: datas/<accountId>/kb_registry.json, encrypted with the SAME key
#  as agent_projects.json - small, rewritten whole on every change.
#
#  Vector storage per KB: datas/<accountId>/kb/<kbId>.sqlite, OUTSIDE the
#  JSON registry encryption (too large/hot to decrypt+re-encrypt per
#  search). Only the chunk TEXT column is encrypted (AES-GCM); embeddings
#  stay plaintext, not meaningfully readable alone. Not full SQLCipher -
#  no overstated security guarantee to the user.
#
#  Embedding provider: generic OpenAI-compatible /embeddings (works with LM
#  Studio, Ollama, vLLM, or any hosted API). Goes through the same
#  is_allowed()/_pin_dns() SSRF protection as the chat proxy, since the URL
#  is user-supplied.
#
#  Vector search: plain SQLite + brute-force cosine similarity (numpy if
#  available, else pure Python) instead of a sqlite-vec dependency - a
#  personal KB's chunk count makes a full scan fast enough with no
#  native-extension build step. Swappable for sqlite-vec later without
#  changing the registry format.
MAX_KB_FILE_SIZE = 25 * 1024 * 1024            # 25 MB/file - PDFs/DOCX are bigger than agent's 5MB text files
MAX_KB_FILES = 5000                            # safety cap per knowledge base
KB_IGNORE_DIRS = AGENT_IGNORE_DIRS             # reuse the agent's ignore list (.git, node_modules, ...)
KB_SUPPORTED_EXT = {
    '.txt', '.md', '.markdown', '.csv', '.tsv', '.log', '.json', '.yaml', '.yml',
    '.py', '.js', '.ts', '.jsx', '.tsx', '.html', '.css', '.c', '.cpp', '.h',
    '.java', '.go', '.rs', '.sh', '.sql', '.xml',
    '.pdf', '.docx', '.pptx', '.xlsx',
}
CHUNK_SIZE_TOKENS_DEFAULT = 512
CHUNK_OVERLAP_DEFAULT = 64
KB_TOP_K_DEFAULT = 8
KB_TOP_K_MAX = 30
_SAFE_KB_ID_RE = re.compile(r'^kb_[A-Za-z0-9]{1,64}$')

def _kb_clamp_top_k(value):
    try:
        return max(1, min(int(value), KB_TOP_K_MAX))
    except (TypeError, ValueError):
        return KB_TOP_K_DEFAULT


def _kb_chunk_overlap(settings):
    value = settings.get('chunkOverlap')
    return CHUNK_OVERLAP_DEFAULT if value in (None, '') else int(value)


# Optional dependencies. The KB feature degrades gracefully rather than
# crashing the proxy at import time if one isn't installed - each code path
# that needs one checks first and returns a clear error instead.
try:
    import sqlite3
except ImportError:
    sqlite3 = None
try:
    import pypdf as _pypdf
except ImportError:
    _pypdf = None
try:
    import docx as _python_docx
except ImportError:
    _python_docx = None
try:
    from pptx import Presentation as _PptxPresentation
except ImportError:
    _PptxPresentation = None
try:
    import openpyxl as _openpyxl
except ImportError:
    _openpyxl = None
try:
    import numpy as _np
except ImportError:
    _np = None
import struct as _struct
import hashlib as _hashlib

# Agent-session-backed registry (own key: 'kb_registry')
def _load_kb_registry(sess):
    """Read+decrypt this account's knowledge-base registry. Same shape/
    pattern as _load_agent_registry() above."""
    return _load_encrypted_registry(sess, 'kb_registry', 'knowledgeBases')

def _save_kb_registry(sess, data):
    _save_encrypted_registry(sess, 'kb_registry', data)

def _rekey_registries(old, new):
    """Caller holds _store_lock. Keep encrypted originals until every write
    succeeds. SQLite chunk text uses the same key as the registry."""
    data = {name: _load_encrypted_registry(old, name, field) for name, field in _REGISTRIES.items()}
    account = old['accountId']

    def rotate_chunks(conn, source, target):
        def reencrypt(blob):
            return _agent_encrypt(target, _agent_decrypt(source, blob))
        conn.create_function('reencrypt', 1, reencrypt)
        with conn:
            conn.execute('UPDATE chunks SET text_encrypted = reencrypt(text_encrypted)')

    def restore(path, previous):
        if previous is not None:
            _atomic_write(path, previous)
        elif os.path.isfile(path):
            os.remove(path)

    with contextlib.ExitStack() as resources, contextlib.ExitStack() as rollback:
        for entry in data['kb_registry']['knowledgeBases']:
            kb_id = entry['id']
            if not _SAFE_KB_ID_RE.fullmatch(kb_id) or _kb_progress.get(kb_id, {}).get('status') in ('pending', 'indexing'):
                raise ValueError('Knowledge base not ready')
            path = _kb_db_path(account, kb_id)
            if os.path.isfile(path):
                resources.enter_context(_kb_locks[kb_id])
                conn = resources.enter_context(contextlib.closing(sqlite3.connect(path)))
                rotate_chunks(conn, old['key'], new['key'])
                rollback.callback(rotate_chunks, conn, new['key'], old['key'])
        for name, registry in data.items():
            path = _key_path(account, name)
            previous = None
            if os.path.isfile(path):
                with open(path, 'rb') as file:
                    previous = file.read()
            elif name != 'agent_projects':
                continue
            rollback.callback(restore, path, previous)
            _save_encrypted_registry(new, name, registry)
        rollback.pop_all()
    return data['agent_projects']

def _kb_validate_file_list(raw_paths):
    """Validates a list of absolute file paths for KB use (exists, is a
    file, supported extension, under the size cap, not inside a blocked
    root). Returns (accepted_realpaths, rejected_basenames) - used by both
    /kb/create (sourceType "files") and /kb/<id>/add-files, so "add
    individual files from various folders" behaves identically whichever
    endpoint it went through."""
    accepted, rejected = [], []
    seen = set()
    for raw in raw_paths[:MAX_KB_FILES]:
        raw = (raw or '').strip()
        if not raw:
            continue
        try:
            fpath = os.path.realpath(raw)
            # A folder source must not be a filesystem root, but a single
            # file directly in a drive root is safe (the indexer only gets
            # that file). Still protect the app's own static/data dirs.
            app_data_path = os.path.realpath(DATA_DIR)
            app_static_path = os.path.realpath(STATIC_DIR)
            in_app_storage = (
                fpath == app_data_path or fpath.startswith(app_data_path + os.sep)
                or fpath == app_static_path or fpath.startswith(app_static_path + os.sep)
            )
            ok = (
                os.path.isfile(fpath)
                and not in_app_storage
                and os.path.splitext(fpath)[1].lower() in KB_SUPPORTED_EXT
                and os.path.getsize(fpath) <= MAX_KB_FILE_SIZE
            )
        except OSError:
            ok = False
        if ok and fpath not in seen:
            accepted.append(fpath)
            seen.add(fpath)
        elif not ok:
            rejected.append(os.path.basename(raw) or raw)
    return accepted, rejected

def _kb_db_path(account_id, kb_id):
    adir = _account_dir(account_id)
    if not adir:
        return None
    kb_dir = os.path.join(adir, 'kb')
    os.makedirs(kb_dir, exist_ok=True)
    return os.path.join(kb_dir, kb_id + '.sqlite')

# Per-file text extraction
def _kb_extract_pages(fpath, ext):
    """Returns (pages, error). `pages` is a list of (page_num_or_None,
    text) tuples - PDFs/PPTX get one entry per page/slide (so search
    results can cite "Seite 12"); everything else is a single entry with
    page=None. On failure, pages is None and error explains why."""
    ext = ext.lower()
    try:
        if ext == '.pdf':
            if not _pypdf:
                return None, 'pypdf not installed (pip install pypdf)'
            pages = []
            reader = _pypdf.PdfReader(fpath)
            for i, page in enumerate(reader.pages):
                try:
                    txt = page.extract_text() or ''
                except Exception:
                    txt = ''
                if txt.strip():
                    pages.append((i + 1, txt))
            return pages, None
        if ext == '.docx':
            if not _python_docx:
                return None, 'python-docx not installed (pip install python-docx)'
            doc = _python_docx.Document(fpath)
            txt = '\n'.join(p.text for p in doc.paragraphs if p.text)
            return ([(None, txt)] if txt.strip() else []), None
        if ext == '.pptx':
            if not _PptxPresentation:
                return None, 'python-pptx not installed (pip install python-pptx)'
            prs = _PptxPresentation(fpath)
            pages = []
            for i, slide in enumerate(prs.slides):
                parts = [shape.text for shape in slide.shapes if getattr(shape, 'has_text_frame', False) and shape.text]
                txt = '\n'.join(parts)
                if txt.strip():
                    pages.append((i + 1, txt))
            return pages, None
        if ext == '.xlsx':
            if not _openpyxl:
                return None, 'openpyxl not installed (pip install openpyxl)'
            # read_only+data_only: streams rows instead of loading the whole
            # workbook, reads cached formula RESULTS not formula strings
            # (so "=SUM(A1:A9)" becomes "142").
            wb = _openpyxl.load_workbook(fpath, read_only=True, data_only=True)
            pages = []
            try:
                for i, ws in enumerate(wb.worksheets):
                    lines = []
                    for row in ws.iter_rows(values_only=True):
                        cells = ['' if c is None else str(c) for c in row]
                        if any(c.strip() for c in cells):
                            lines.append('\t'.join(cells))
                    txt = f'[{ws.title}]\n' + '\n'.join(lines)
                    if lines:
                        pages.append((i + 1, txt))
            finally:
                wb.close()
            return pages, None
        # Plain text / markdown / code / csv / etc. - read as UTF-8, best-effort.
        with open(fpath, 'r', encoding='utf-8', errors='ignore') as f:
            txt = f.read()
        return ([(None, txt)] if txt.strip() else []), None
    except Exception as e:
        return None, str(e)

# Chunking
def _kb_chunk_text(text, chunk_tokens, overlap_tokens):
    """Word-based sliding-window chunking - word count as a simple,
    model-independent proxy for token count (exact token counting isn't
    critical for retrieval quality). Tries to end each chunk on a
    sentence boundary within its last ~15% rather than a hard
    mid-sentence cut, when one is nearby."""
    words = text.split()
    if not words:
        return []
    chunk_tokens = max(32, int(chunk_tokens or CHUNK_SIZE_TOKENS_DEFAULT))
    overlap_tokens = max(0, min(int(overlap_tokens or 0), chunk_tokens - 1))
    n = len(words)
    chunks = []
    i = 0
    while i < n:
        end = min(i + chunk_tokens, n)
        if end < n:
            floor = max(i + overlap_tokens + 1, end - int(chunk_tokens * 0.15))
            for boundary in range(end, floor - 1, -1):
                if words[boundary - 1].endswith(('.', '!', '?')):
                    end = boundary
                    break
        chunks.append(' '.join(words[i:end]))
        if end == n:
            break
        i = end - overlap_tokens
    return chunks

# Embedding call: generic OpenAI-compatible /embeddings
def _kb_get_embeddings(texts, embedding_cfg):
    """embedding_cfg: {baseUrl, model, apiKey?, lanConfirmed?}. Not tied
    to any single tool - works with anything speaking the OpenAI
    /embeddings shape (LM Studio, Ollama, vLLM, AnythingLLM, hosted
    APIs, ...). SSRF-protected the same way as the existing chat proxy
    (is_allowed()/_pin_dns() are defined further below in this file but
    resolved at call time, after the whole module has loaded)."""
    base_url = (embedding_cfg.get('baseUrl') or '').strip().rstrip('/')
    if not base_url:
        raise ValueError('No embedding server URL configured (see knowledge base settings).')
    if not texts:
        return []
    # Users sometimes paste the full /embeddings URL from a curl example;
    # normalize either form back to the OpenAI-compatible base URL.
    base_url = re.sub(r'/(?:models|embeddings)$', '', base_url, flags=re.IGNORECASE)
    url = base_url + '/embeddings'
    ok, reason, needs_confirm, pinned_ip = is_allowed(url, 'POST', confirmed=bool(embedding_cfg.get('lanConfirmed')))
    if not ok:
        raise ValueError(reason + (' (confirm the address in the knowledge base settings first)' if needs_confirm else ''))
    headers = {'Content-Type': 'application/json'}
    api_key = (embedding_cfg.get('apiKey') or '').strip()
    headers['Authorization'] = f'Bearer {api_key or "not-needed"}'
    target_host = urlparse(url).hostname or ''
    with _pin_dns(target_host, pinned_ip):
        resp = requests.post(
            url, json={'model': embedding_cfg.get('model') or '', 'input': texts},
            headers=headers, timeout=(10, 120),
        )
    resp.raise_for_status()
    data = resp.json().get('data', [])
    if not isinstance(data, list) or len(data) != len(texts):
        raise ValueError('Embedding server returned an unexpected number of vectors.')
    indices = [item.get('index', i) for i, item in enumerate(data)]
    if sorted(indices) != list(range(len(texts))):
        raise ValueError('Embedding server returned invalid vector indices.')
    vectors = [item['embedding'] for _, item in sorted(zip(indices, data), key=lambda pair: pair[0])]
    if any(not isinstance(vec, list) or not vec for vec in vectors):
        raise ValueError('Embedding server returned an empty or invalid vector.')
    return vectors

# Vector store (plain SQLite, brute-force cosine search)
_kb_locks = defaultdict(threading.Lock)   # kbId -> Lock, guards that KB's sqlite file
_kb_progress = {}                         # kbId -> {'status','done','total','error'} (in-RAM only)

def _kb_open_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute('''CREATE TABLE IF NOT EXISTS chunks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_file TEXT, page INTEGER, chunk_index INTEGER,
        text_encrypted TEXT, content_hash TEXT, embedding BLOB
    )''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_chunks_source ON chunks(source_file)')
    return conn

def _kb_pack_vec(vec):
    return _struct.pack(f'{len(vec)}f', *vec)

def _kb_unpack_vec(blob):
    n = len(blob) // 4
    return _struct.unpack(f'{n}f', blob)

def _kb_cosine_search(conn, query_vec, top_k):
    rows = conn.execute(
        'SELECT id, source_file, page, chunk_index, text_encrypted, embedding FROM chunks'
    ).fetchall()
    if not rows:
        return []
    if any(len(row[-1]) != len(query_vec) * 4 for row in rows):
        raise ValueError('Embedding dimensions differ from the index. Use the original model or re-index.')
    scored = []
    if _np is not None:
        q = _np.asarray(query_vec, dtype='float32')
        qn = q / (float(_np.linalg.norm(q)) or 1e-9)
        for rid, src, page, cidx, text_enc, emb_blob in rows:
            v = _np.frombuffer(emb_blob, dtype='float32')
            vn = v / (float(_np.linalg.norm(v)) or 1e-9)
            scored.append((float(_np.dot(qn, vn)), rid, src, page, cidx, text_enc))
    else:
        import math
        qnorm = math.sqrt(sum(x * x for x in query_vec)) or 1e-9
        for rid, src, page, cidx, text_enc, emb_blob in rows:
            v = _kb_unpack_vec(emb_blob)
            dot = sum(a * b for a, b in zip(query_vec, v))
            vnorm = math.sqrt(sum(x * x for x in v)) or 1e-9
            scored.append((dot / (qnorm * vnorm), rid, src, page, cidx, text_enc))
    scored.sort(key=lambda t: t[0], reverse=True)
    return scored[:top_k]

# Background indexing
def _kb_run_index(account_id, kb_id, sess_key, full_reindex=True):
    """Runs in a background thread (started from /kb/create and
    /kb/reindex) - walks the KB's folder, extracts+chunks+embeds+stores
    every supported file, updating _kb_progress as it goes so
    /kb/<id>/status can report it without blocking the chat. Writes the
    final result into the persistent (encrypted) registry when done."""
    progress = _kb_progress.setdefault(kb_id, {})
    progress.update({'status': 'indexing', 'done': 0, 'total': 0, 'error': None})
    sess = {'accountId': account_id, 'key': sess_key, 'ts': time.time()}
    staged_path = None
    try:
        registry = _load_kb_registry(sess)
        entry = next((k for k in registry['knowledgeBases'] if k.get('id') == kb_id), None)
        if not entry:
            progress.update({'status': 'error', 'error': 'Knowledge base was deleted.'})
            return
        root = os.path.realpath(entry.get('path') or '') if entry.get('path') else ''
        if root and (not os.path.isdir(root) or _is_blocked_root(root)):
            progress.update({'status': 'error', 'error': 'Folder no longer accessible.'})
            return
        settings = entry.get('settings') or {}
        embedding_cfg = settings.get('embedding') or {}
        chunk_tokens = settings.get('chunkTokens') or CHUNK_SIZE_TOKENS_DEFAULT
        chunk_overlap = _kb_chunk_overlap(settings)

        # `files` maps every indexed path to the citation/dedup "source"
        # label, so same-named files from different folders stay distinct.
        files = []      # list of (abs_path, label)
        seen_abs = set()
        excluded_abs = {os.path.realpath(p) for p in (entry.get('excludedFiles') or [])}
        if root:
            for dirpath, dirs, filenames in os.walk(root):
                dirs[:] = sorted(d for d in dirs if d not in KB_IGNORE_DIRS and not d.startswith('.'))
                for fn in sorted(filenames):
                    if fn.startswith('.') or os.path.splitext(fn)[1].lower() not in KB_SUPPORTED_EXT:
                        continue
                    fpath = os.path.join(dirpath, fn)
                    try:
                        if os.path.realpath(fpath) in excluded_abs or os.path.getsize(fpath) > MAX_KB_FILE_SIZE:
                            continue
                    except OSError:
                        continue
                    rel = os.path.relpath(fpath, root).replace('\\', '/')
                    files.append((fpath, rel))
                    seen_abs.add(os.path.realpath(fpath))
                    if len(files) >= MAX_KB_FILES:
                        break
                if len(files) >= MAX_KB_FILES:
                    break
        for fpath in (entry.get('fileList') or []):
            if len(files) >= MAX_KB_FILES:
                break
            try:
                fpath = os.path.realpath(fpath)
                if not os.path.isfile(fpath) or fpath in seen_abs or fpath in excluded_abs:
                    continue
                if os.path.getsize(fpath) > MAX_KB_FILE_SIZE:
                    continue
            except OSError:
                continue
            parent_name = os.path.basename(os.path.dirname(fpath))
            label = f'{parent_name}/{os.path.basename(fpath)}' if parent_name else os.path.basename(fpath)
            files.append((fpath, label))
            seen_abs.add(fpath)

        db_path = _kb_db_path(account_id, kb_id)
        lock = _kb_locks[kb_id]
        embed_dim = None
        index_path = db_path
        if full_reindex:
            # Keep the existing index searchable while embeddings are being rebuilt.
            fd, staged_path = tempfile.mkstemp(suffix='.sqlite', dir=os.path.dirname(db_path))
            os.close(fd)
            index_path = staged_path
        else:
            # Incremental run (e.g. /kb/<id>/add-files): only embed files not
            # already indexed - v1 has no change detection, so an already
            # indexed file is assumed unchanged and skipped, not duplicated.
            with lock, contextlib.closing(_kb_open_db(db_path)) as conn:
                already = {row[0] for row in conn.execute('SELECT DISTINCT source_file FROM chunks')}
                row = conn.execute('SELECT length(embedding) FROM chunks LIMIT 1').fetchone()
                if row:
                    embed_dim = row[0] // 4
            files = [(fpath, rel) for fpath, rel in files if rel not in already]
        progress['total'] = len(files)

        failed_files = []
        for fpath, rel in files:
            ext = os.path.splitext(fpath)[1].lower()
            pages, err = _kb_extract_pages(fpath, ext)
            if err or not pages:
                if err:
                    failed_files.append(f'{rel} ({err})')
                progress['done'] += 1
                continue

            to_embed = []  # (page_num, chunk_idx, text)
            for page_num, page_text in pages:
                for idx, piece in enumerate(_kb_chunk_text(page_text, chunk_tokens, chunk_overlap)):
                    to_embed.append((page_num, idx, piece))
            if not to_embed:
                progress['done'] += 1
                continue

            try:
                BATCH = 64
                all_vecs = []
                for b in range(0, len(to_embed), BATCH):
                    batch_texts = [t[2] for t in to_embed[b:b + BATCH]]
                    all_vecs.extend(_kb_get_embeddings(batch_texts, embedding_cfg))
                file_dim = len(all_vecs[0]) if embed_dim is None else embed_dim
                if any(len(vec) != file_dim for vec in all_vecs):
                    raise ValueError('Embedding dimensions differ within the index.')
                packed_vecs = [_kb_pack_vec(vec) for vec in all_vecs]
            except Exception as e:
                failed_files.append(f'{rel} ({e})')
                progress['done'] += 1
                continue

            with lock, contextlib.closing(_kb_open_db(index_path)) as conn, conn:
                for (page_num, idx, piece), vec in zip(to_embed, packed_vecs):
                    text_enc = _agent_encrypt(sess_key, {'t': piece})
                    conn.execute(
                        'INSERT INTO chunks (source_file, page, chunk_index, text_encrypted, content_hash, embedding) '
                        'VALUES (?,?,?,?,?,?)',
                        (rel, page_num, idx, text_enc, _hashlib.sha256(piece.encode('utf-8')).hexdigest(), vec)
                    )
            embed_dim = file_dim
            progress['done'] += 1

        with lock, contextlib.closing(_kb_open_db(index_path)) as conn:
            file_count, chunk_count = conn.execute(
                'SELECT COUNT(DISTINCT source_file), COUNT(*) FROM chunks'
            ).fetchone()
        status = 'ready_with_errors' if failed_files else 'ready'
        with _store_lock:
            registry = _load_kb_registry(sess)
            entry = next((k for k in registry['knowledgeBases'] if k.get('id') == kb_id), None)
            if entry:
                preserve = staged_path and failed_files and os.path.isfile(db_path)
                state = entry.setdefault('indexState', {})
                if not preserve:
                    if staged_path:
                        with lock:
                            os.replace(staged_path, db_path)
                        staged_path = None
                    state.update(fileCount=file_count, chunkCount=chunk_count,
                                 embeddingDim=embed_dim, lastIndexed=time.time())
                state.update(status=status, failedFiles=failed_files[:50], error=None)
                _save_kb_registry(sess, registry)
        progress['status'] = status
    except Exception as e:
        progress.update({'status': 'error', 'error': str(e)})
    finally:
        if staged_path:
            with contextlib.suppress(FileNotFoundError):
                os.remove(staged_path)

# Same shape as _agent_error/_agent_ok above - kept as separate names for
# readability in /kb/* routes, but same implementation.
_kb_error = _agent_error
_kb_ok = _agent_ok

# Shared decorator for /kb/* views: handles the OPTIONS preflight,
# requires a valid agent session, and checks <kb_id> format up front.
def _kb_route(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        sess, err = _require_unlocked_session(_kb_error)
        if err: return err
        kb_id = kwargs.get('kb_id')
        if kb_id is not None and not _SAFE_KB_ID_RE.match(kb_id):
            return _kb_error('Invalid id.', 400)
        return f(sess, *args, **kwargs)
    return wrapper

# Looks up a knowledge base by id in an already-loaded registry. Returns
# (entry, None) or (None, error_response) - replaces the "find or 404" block
# every entry-scoped route used to repeat.
def _kb_require_entry(registry, kb_id):
    entry = next((k for k in registry['knowledgeBases'] if k.get('id') == kb_id), None)
    if not entry:
        return None, _kb_error('Knowledge base not found.', 404)
    return entry, None

# ── /kb/create - register a folder or an explicit file list as a new
#    knowledge base and start indexing ──
@app.route('/kb/create', methods=['POST', 'OPTIONS'])
@_kb_route
def kb_create(sess):
    if sqlite3 is None:
        return _kb_error('sqlite3 is not available in this Python installation.', 500)
    try: body = request.get_json(force=True, silent=True) or {}
    except Exception: body = {}
    name = (body.get('name') or '').strip()
    source_type = (body.get('sourceType') or 'folder').strip()
    if not name or len(name) > 96:
        return _kb_error('Invalid name (1-96 characters).')
    if source_type not in ('folder', 'files'):
        return _kb_error('sourceType must be "folder" or "files".')

    target = ''
    file_list = []
    if source_type == 'folder':
        raw_path = (body.get('path') or '').strip()
        if not raw_path:
            return _kb_error('Please provide a folder path.')
        target = os.path.realpath(raw_path)
        if not os.path.isdir(target):
            return _kb_error('Folder not found.', 404)
        if _is_blocked_root(target):
            return _kb_error('This folder is not allowed for security reasons.', 403)
    else:
        # "Individual files" mode: any files from any folders, no common
        # root required. Silently skips invalid paths rather than failing
        # the whole create; skipped ones are reported in `filesRejected`.
        raw_list = body.get('fileList') or []
        allow_empty_upload = bool(body.get('allowEmptyFileList'))
        if not isinstance(raw_list, list) or (not raw_list and not allow_empty_upload):
            return _kb_error('Please provide at least one file.')
        file_list, rejected = _kb_validate_file_list(raw_list)
        if not file_list and not allow_empty_upload:
            return _kb_error('None of the given files could be used.')

    embedding = body.get('embedding') or {}
    with _store_lock:
        registry = _load_kb_registry(sess)
        kb_id = 'kb_' + os.urandom(8).hex()
        entry = {
            'id': kb_id, 'name': name, 'sourceType': source_type,
            'path': target, 'fileList': file_list,
            'createdAt': time.time(),
            'settings': {
                'embedding': {
                    'baseUrl': (embedding.get('baseUrl') or '').strip(),
                    'model': (embedding.get('model') or '').strip(),
                    'apiKey': (embedding.get('apiKey') or '').strip(),
                },
                'chunkTokens': int(body.get('chunkTokens') or CHUNK_SIZE_TOKENS_DEFAULT),
                'chunkOverlap': _kb_chunk_overlap(body),
                'reranker': bool(body.get('reranker')),
                'topK': _kb_clamp_top_k(body.get('topK') or KB_TOP_K_DEFAULT),
            },
            'indexState': {
                'status': 'awaiting_upload' if source_type == 'files' and not file_list else 'pending',
                'fileCount': 0, 'chunkCount': 0, 'lastIndexed': None,
            },
        }
        registry['knowledgeBases'].append(entry)
        _save_kb_registry(sess, registry)
        if source_type == 'folder' or file_list:
            _kb_progress[kb_id] = {'status': 'pending'}
    # A drag-and-drop-only KB is intentionally created empty and receives
    # its files in the following /upload-files request; starting an empty
    # index job here would race that request and fail with 409.
    if source_type == 'folder' or file_list:
        threading.Thread(target=_kb_run_index, args=(sess['accountId'], kb_id, sess['key'], True), daemon=True).start()
    resp = {'id': kb_id, 'name': name, 'path': target}
    if source_type == 'files':
        resp['filesAdded'] = len(file_list)
        if rejected:
            resp['filesRejected'] = rejected
    return _kb_ok(resp)

# /kb/list
@app.route('/kb/list', methods=['GET', 'OPTIONS'])
@_kb_route
def kb_list(sess):
    registry = _load_kb_registry(sess)
    out = []
    for kb in registry['knowledgeBases']:
        raw_path = kb.get('path') or ''
        target = os.path.realpath(raw_path) if raw_path else ''
        file_list = kb.get('fileList') or []
        folder_missing = bool(target) and not (os.path.isdir(target) and not _is_blocked_root(target))
        existing_files = [f for f in file_list if os.path.isfile(f)]
        # "missing" means nothing this KB points at is reachable any more -
        # a folder-based KB with a few gone extra files isn't "missing",
        # only fully empty/unreachable ones are.
        missing = folder_missing and not existing_files if target else (bool(file_list) and not existing_files)
        settings = dict(kb.get('settings') or {})
        emb = dict(settings.get('embedding') or {})
        if emb.get('apiKey'):
            emb['apiKey'] = '••••••••'   # never send the real key back in a listing
        settings['embedding'] = emb
        folders = {os.path.dirname(f) for f in file_list}
        index_state = dict(kb.get('indexState') or {})
        live = _kb_progress.get(kb['id'])
        if live and live.get('status') in ('indexing', 'error'):
            index_state.update(live)
        out.append({
            'id': kb['id'], 'name': kb['name'], 'sourceType': kb.get('sourceType'),
            'path': target, 'fileCount': len(file_list), 'folderCount': len(folders),
            'missing': missing,
            'settings': settings, 'indexState': index_state,
        })
    return _kb_ok({'knowledgeBases': out})

# /kb/<id>/status - polling target while indexing runs in the background
@app.route('/kb/<kb_id>/status', methods=['GET', 'OPTIONS'])
@_kb_route
def kb_status(sess, kb_id):
    live = _kb_progress.get(kb_id)
    if live:
        return _kb_ok({'status': live.get('status'), 'done': live.get('done', 0),
                       'total': live.get('total', 0), 'error': live.get('error')})
    registry = _load_kb_registry(sess)
    entry, err = _kb_require_entry(registry, kb_id)
    if err: return err
    state = entry.get('indexState') or {}
    fc = state.get('fileCount', 0)
    return _kb_ok({'status': state.get('status', 'pending'), 'done': fc, 'total': fc, 'error': None})

# /kb/<id>/sources - list and remove individual indexed sources
@app.route('/kb/<kb_id>/sources', methods=['GET', 'DELETE', 'OPTIONS'])
@_kb_route
def kb_sources(sess, kb_id):
    if _kb_progress.get(kb_id, {}).get('status') in ('pending', 'indexing'):
        return _kb_error('Please wait for indexing to finish first.', 409)
    with _store_lock:
        registry = _load_kb_registry(sess)
        entry, err = _kb_require_entry(registry, kb_id)
        if err: return err
        root = os.path.realpath(entry.get('path') or '') if entry.get('path') else ''
        excluded = {os.path.realpath(p) for p in (entry.get('excludedFiles') or [])}
        sources, seen = [], set()
        def add_source(path, label, source_type):
            path = os.path.realpath(path)
            if path in seen or path in excluded or not os.path.isfile(path): return
            seen.add(path); sources.append({'path': path, 'label': label, 'sourceType': source_type})
        if root and os.path.isdir(root):
            for dirpath, dirs, filenames in os.walk(root):
                dirs[:] = [d for d in dirs if d not in KB_IGNORE_DIRS and not d.startswith('.')]
                for fn in filenames:
                    path = os.path.join(dirpath, fn)
                    if not fn.startswith('.') and os.path.splitext(fn)[1].lower() in KB_SUPPORTED_EXT:
                        add_source(path, os.path.relpath(path, root).replace('\\', '/'), 'folder')
        for path in entry.get('fileList') or []:
            path = os.path.realpath(path)
            parent = os.path.basename(os.path.dirname(path))
            add_source(path, f'{parent}/{os.path.basename(path)}' if parent else os.path.basename(path), 'file')
        if request.method == 'GET':
            return _kb_ok({'sources': sources})
        try: body = request.get_json(force=True, silent=True) or {}
        except Exception: body = {}
        paths = body.get('paths') or []
        if not isinstance(paths, list) or not paths:
            return _kb_error('Please provide at least one source path.')
        selected = {os.path.realpath(p) for p in paths}
        removable = [s for s in sources if s['path'] in selected]
        if not removable:
            return _kb_error('No matching sources found.', 404)
        labels = [s['label'] for s in removable]
        entry['fileList'] = [p for p in (entry.get('fileList') or []) if os.path.realpath(p) not in selected]
        entry['excludedFiles'] = sorted(excluded | {s['path'] for s in removable if s['sourceType'] == 'folder'})
        _save_kb_registry(sess, registry)
    db_path = _kb_db_path(sess['accountId'], kb_id)
    file_count, chunk_count = 0, 0
    if db_path and os.path.isfile(db_path):
        with _kb_locks[kb_id]:
            conn = _kb_open_db(db_path)
            conn.executemany('DELETE FROM chunks WHERE source_file = ?', [(label,) for label in labels])
            file_count = conn.execute('SELECT COUNT(DISTINCT source_file) FROM chunks').fetchone()[0]
            chunk_count = conn.execute('SELECT COUNT(*) FROM chunks').fetchone()[0]
            conn.commit(); conn.close()
    with _store_lock:
        registry = _load_kb_registry(sess)
        entry = next((k for k in registry['knowledgeBases'] if k.get('id') == kb_id), None)
        if entry:
            state = entry.setdefault('indexState', {})
            state['fileCount'], state['chunkCount'] = file_count, chunk_count
            _save_kb_registry(sess, registry)
    return _kb_ok({'removed': len(removable)})

# /kb/<id>/reindex - full re-index (no change detection in v1, see spec 9/Phase2)
@app.route('/kb/<kb_id>/reindex', methods=['POST', 'OPTIONS'])
@_kb_route
def kb_reindex(sess, kb_id):
    with _store_lock:
        registry = _load_kb_registry(sess)
        entry, err = _kb_require_entry(registry, kb_id)
        if err: return err
        if entry.get('sourceType') == 'import':
            return _kb_error('Re-indexing requires the original source files. Create a knowledge base from those files.', 409)
        if _kb_progress.get(kb_id, {}).get('status') in ('pending', 'indexing'):
            return _kb_error('Already indexing.', 409)
        # Persist the transition before starting the background thread, or
        # the list endpoint's progress polling sees a stale "ready" state
        # and re-indexing appears to do nothing.
        entry.setdefault('indexState', {}).update(status='pending', error=None)
        _save_kb_registry(sess, registry)
        _kb_progress[kb_id] = {'status': 'pending', 'done': 0, 'total': 0, 'error': None}
    threading.Thread(target=_kb_run_index, args=(sess['accountId'], kb_id, sess['key'], True), daemon=True).start()
    return _kb_ok({'ok': True})

# GET /kb/<id>/export - decrypt every chunk and return a plain-JSON dump.
# Deliberately NOT encrypted, for portability to a *different*
# account/password whose key can't decrypt this one's bytes; frontend must
# warn "unencrypted" before download (db.js). Embedding apiKey is never
# included - it's a per-account credential, not KB data.
EXPORT_FORMAT_VERSION = 1

@app.route('/kb/<kb_id>/export', methods=['GET', 'OPTIONS'])
@_kb_route
def kb_export(sess, kb_id):
    registry = _load_kb_registry(sess)
    entry, err = _kb_require_entry(registry, kb_id)
    if err: return err
    db_path = _kb_db_path(sess['accountId'], kb_id)
    chunks_out = []
    if db_path and os.path.isfile(db_path):
        lock = _kb_locks[kb_id]
        with lock:
            conn = _kb_open_db(db_path)
            try:
                rows = conn.execute(
                    'SELECT source_file, page, chunk_index, text_encrypted, content_hash, embedding FROM chunks'
                ).fetchall()
            finally:
                conn.close()
        for src, page, cidx, text_enc, chash, emb_blob in rows:
            try:
                text = _agent_decrypt(sess['key'], text_enc).get('t', '')
            except Exception:
                continue  # skip a chunk we can't decrypt rather than fail the whole export
            chunks_out.append({
                'sourceFile': os.path.basename(src or ''),  # basename only - the exporter's local
                'page': page,                                # folder layout isn't the importer's business
                'chunkIndex': cidx,
                'text': text,
                'contentHash': chash,
                'embedding': list(_kb_unpack_vec(emb_blob)) if emb_blob else None,
            })
    settings = entry.get('settings') or {}
    embedding_cfg = settings.get('embedding') or {}
    return _kb_ok({
        'kiconnectExport': 'kb/v1',
        'formatVersion': EXPORT_FORMAT_VERSION,
        'exportedAt': time.time(),
        'name': entry.get('name') or 'Knowledge base',
        'settings': {
            # baseUrl/model travel along as a hint for the importing account's
            # own embedding setup - the apiKey does not (see comment above).
            'embedding': {'baseUrl': embedding_cfg.get('baseUrl') or '', 'model': embedding_cfg.get('model') or ''},
            'chunkTokens': settings.get('chunkTokens') or CHUNK_SIZE_TOKENS_DEFAULT,
            'chunkOverlap': _kb_chunk_overlap(settings),
            'reranker': bool(settings.get('reranker')),
            'topK': _kb_clamp_top_k(settings.get('topK') or KB_TOP_K_DEFAULT),
        },
        'chunkCount': len(chunks_out),
        'chunks': chunks_out,
    })

# POST /kb/import - takes a kb/v1 export and re-encrypts every chunk under
# *this* session's key. Embeddings are reused as-is if the importing
# account uses the same embedding model; a mismatch is a warning, not a
# hard error, since dimensions can't be verified until re-indexed.
@app.route('/kb/import', methods=['POST', 'OPTIONS'])
@_kb_route
def kb_import(sess):
    # Keep a password change from rotating keys halfway through an import.
    with _store_lock:
        return _kb_import_locked(sess)

def _kb_import_locked(sess):
    if sqlite3 is None:
        return _kb_error('sqlite3 is not available in this Python installation.', 500)
    try: body = request.get_json(force=True, silent=True) or {}
    except Exception: body = {}
    export = body.get('export') or {}
    if export.get('kiconnectExport') != 'kb/v1':
        return _kb_error('This file is not a recognized knowledge-base export.')
    chunks_in = export.get('chunks')
    if not isinstance(chunks_in, list):
        return _kb_error('Export file has no chunks array.')
    if len(chunks_in) > 200000:
        return _kb_error('Export is too large to import in one request.')

    name = (body.get('name') or export.get('name') or 'Imported knowledge base').strip()[:96]
    src_settings = export.get('settings') or {}
    embedding_cfg = src_settings.get('embedding') or {}
    # An apiKey can optionally be supplied fresh in the import request itself
    # (the export never carries one) so the KB is immediately searchable.
    new_embedding = body.get('embedding') or {}

    with _store_lock:
        registry = _load_kb_registry(sess)
        kb_id = 'kb_' + os.urandom(8).hex()
        entry = {
            'id': kb_id, 'name': name, 'sourceType': 'import',
            'path': '', 'fileList': [],
            'createdAt': time.time(),
            'settings': {
                'embedding': {
                    'baseUrl': (new_embedding.get('baseUrl') or embedding_cfg.get('baseUrl') or '').strip(),
                    'model': (new_embedding.get('model') or embedding_cfg.get('model') or '').strip(),
                    'apiKey': (new_embedding.get('apiKey') or '').strip(),
                },
                'chunkTokens': int(src_settings.get('chunkTokens') or CHUNK_SIZE_TOKENS_DEFAULT),
                'chunkOverlap': _kb_chunk_overlap(src_settings),
                'reranker': bool(src_settings.get('reranker')),
                'topK': _kb_clamp_top_k(src_settings.get('topK') or KB_TOP_K_DEFAULT),
            },
            'indexState': {'status': 'indexing', 'fileCount': 0, 'chunkCount': 0, 'lastIndexed': None},
        }
        registry['knowledgeBases'].append(entry)
        _save_kb_registry(sess, registry)

    db_path = _kb_db_path(sess['accountId'], kb_id)
    if not db_path:
        return _kb_error('Unable to prepare storage for the imported knowledge base.', 500)
    MAX_IMPORT_CHUNK_CHARS = 20000  # guards against a crafted export ballooning memory/disk
    embed_dim, inserted, sources, skipped = None, 0, set(), 0
    conn = _kb_open_db(db_path)
    try:
        for c in chunks_in:
            text = (c.get('text') or '').strip()[:MAX_IMPORT_CHUNK_CHARS]
            emb = c.get('embedding')
            if not text or not isinstance(emb, list) or not emb:
                skipped += 1
                continue
            try:
                vec = [float(x) for x in emb]
            except (TypeError, ValueError):
                skipped += 1
                continue
            if embed_dim is None:
                embed_dim = len(vec)
            elif len(vec) != embed_dim:
                skipped += 1  # inconsistent vector size - can't sit in the same brute-force index
                continue
            src = os.path.basename(c.get('sourceFile') or 'imported')
            sources.add(src)
            text_enc = _agent_encrypt(sess['key'], {'t': text})
            content_hash = _hashlib.sha256(text.encode('utf-8')).hexdigest()
            conn.execute(
                'INSERT INTO chunks (source_file, page, chunk_index, text_encrypted, content_hash, embedding) '
                'VALUES (?, ?, ?, ?, ?, ?)',
                (src, c.get('page'), c.get('chunkIndex') or 0, text_enc, content_hash, _kb_pack_vec(vec))
            )
            inserted += 1
        conn.commit()
    finally:
        conn.close()

    with _store_lock:
        registry = _load_kb_registry(sess)
        entry = next((k for k in registry['knowledgeBases'] if k.get('id') == kb_id), None)
        if entry:
            entry['fileList'] = []
            entry['indexState'] = {
                'status': 'ready', 'fileCount': len(sources), 'chunkCount': inserted,
                'lastIndexed': time.time(), 'embeddingDim': embed_dim,
            }
            _save_kb_registry(sess, registry)

    resp = {'id': kb_id, 'name': name, 'imported': inserted, 'skipped': skipped}
    if embedding_cfg.get('model') and embedding_cfg.get('model') != entry['settings']['embedding']['model']:
        resp['warning'] = 'Use the source knowledge base’s embedding model for consistent search results.'
    return _kb_ok(resp)

# DELETE /kb/<id> - unregister + remove its vector DB (source folder untouched)
@app.route('/kb/<kb_id>', methods=['DELETE', 'OPTIONS'])
@_kb_route
def kb_delete(sess, kb_id):
    with _store_lock:
        registry = _load_kb_registry(sess)
        before = len(registry['knowledgeBases'])
        registry['knowledgeBases'] = [k for k in registry['knowledgeBases'] if k.get('id') != kb_id]
        if len(registry['knowledgeBases']) == before:
            return _kb_error('Knowledge base not found.', 404)
        _save_kb_registry(sess, registry)
    _kb_progress.pop(kb_id, None)
    db_path = _kb_db_path(sess['accountId'], kb_id)
    try:
        if db_path and os.path.isfile(db_path):
            os.remove(db_path)
    except OSError:
        pass
    return _kb_ok({'ok': True})

# /kb/<id>/search - embed the query, top-k cosine search, decrypt+return chunks
@app.route('/kb/<kb_id>/search', methods=['POST', 'OPTIONS'])
@_kb_route
def kb_search(sess, kb_id):
    try: body = request.get_json(force=True, silent=True) or {}
    except Exception: body = {}
    query = (body.get('query') or '').strip()
    if not query:
        return _kb_error('No query provided.')
    registry = _load_kb_registry(sess)
    entry, err = _kb_require_entry(registry, kb_id)
    if err: return err
    # An explicit topK in the request wins (e.g. merging several active
    # KBs); otherwise falls back to this KB's own configured topK, not a
    # hardcoded value.
    stored_top_k = (entry.get('settings') or {}).get('topK', KB_TOP_K_DEFAULT)
    top_k = _kb_clamp_top_k(body.get('topK')) if 'topK' in body else _kb_clamp_top_k(stored_top_k)
    embedding_cfg = (entry.get('settings') or {}).get('embedding') or {}
    db_path = _kb_db_path(sess['accountId'], kb_id)
    if not db_path or not os.path.isfile(db_path):
        return _kb_ok({'results': []})
    try:
        vecs = _kb_get_embeddings([query], embedding_cfg)
    except Exception as e:
        return _kb_error(f'Embedding request failed: {e}', 502)
    if not vecs:
        return _kb_ok({'results': []})
    lock = _kb_locks[kb_id]
    with lock:
        conn = _kb_open_db(db_path)
        try:
            scored = _kb_cosine_search(conn, vecs[0], top_k)
        except ValueError as e:
            return _kb_error(str(e), 409)
        finally:
            conn.close()
    results = []
    for score, rid, src, page, cidx, text_enc in scored:
        try:
            text = _agent_decrypt(sess['key'], text_enc).get('t', '')
        except Exception:
            text = ''
        results.append({'text': text, 'source': src, 'page': page, 'chunkIndex': cidx, 'score': round(score, 4)})
    return _kb_ok({'results': results})

# PATCH /kb/<id>/settings - name/embedding provider/chunking/reranker/topK
@app.route('/kb/<kb_id>/settings', methods=['PATCH', 'OPTIONS'])
@_kb_route
def kb_update_settings(sess, kb_id):
    try: body = request.get_json(force=True, silent=True) or {}
    except Exception: body = {}
    with _store_lock:
        registry = _load_kb_registry(sess)
        entry, err = _kb_require_entry(registry, kb_id)
        if err: return err
        settings = entry.setdefault('settings', {})
        if 'embedding' in body:
            emb = settings.setdefault('embedding', {})
            new_emb = body.get('embedding') or {}
            if 'baseUrl' in new_emb: emb['baseUrl'] = (new_emb.get('baseUrl') or '').strip()
            if 'model' in new_emb: emb['model'] = (new_emb.get('model') or '').strip()
            # Only overwrite the stored key if a real (non-masked) value was sent -
            # kb_list() only ever returns "••••••••" as a placeholder, never the key itself.
            if 'apiKey' in new_emb and new_emb.get('apiKey') != '••••••••':
                emb['apiKey'] = (new_emb.get('apiKey') or '').strip()
        if 'chunkTokens' in body:
            settings['chunkTokens'] = int(body.get('chunkTokens') or CHUNK_SIZE_TOKENS_DEFAULT)
        if 'chunkOverlap' in body:
            settings['chunkOverlap'] = _kb_chunk_overlap(body)
        if 'reranker' in body:
            settings['reranker'] = bool(body.get('reranker'))
        if 'topK' in body:
            settings['topK'] = _kb_clamp_top_k(body.get('topK'))
        if (body.get('name') or '').strip():
            entry['name'] = body['name'].strip()[:96]
        _save_kb_registry(sess, registry)
    return _kb_ok({'ok': True})

# POST /kb/<id>/add-files - append individual files (from any folders) to
# an existing KB, works for both "folder" and "files" KBs. Only
# embeds+indexes the newly added files (full_reindex=False).
@app.route('/kb/<kb_id>/add-files', methods=['POST', 'OPTIONS'])
@_kb_route
def kb_add_files(sess, kb_id):
    try: body = request.get_json(force=True, silent=True) or {}
    except Exception: body = {}
    raw_paths = body.get('paths') or []
    if not isinstance(raw_paths, list) or not raw_paths:
        return _kb_error('Please provide at least one file.')
    if _kb_progress.get(kb_id, {}).get('status') == 'indexing':
        return _kb_error('Already indexing - please wait for it to finish first.', 409)
    with _store_lock:
        registry = _load_kb_registry(sess)
        entry, err = _kb_require_entry(registry, kb_id)
        if err: return err
        existing = {os.path.realpath(p) for p in (entry.get('fileList') or [])}
        accepted, rejected = _kb_validate_file_list(raw_paths)
        new_files = [p for p in accepted if p not in existing]
        already = [os.path.basename(p) for p in accepted if p in existing]
        if not new_files and not rejected and not already:
            return _kb_error('No usable files given.')
        entry.setdefault('fileList', [])
        entry['fileList'].extend(new_files)
        if new_files:
            entry['indexState'] = {'status': 'pending', 'fileCount': 0, 'chunkCount': 0, 'lastIndexed': None}
        _save_kb_registry(sess, registry)
    if new_files:
        # Incremental: re-embeds/inserts only the newly added files, leaving
        # the rest of the index untouched (full_reindex=False).
        _kb_progress[kb_id] = {'status': 'pending', 'done': 0, 'total': 0, 'error': None}
        threading.Thread(target=_kb_run_index, args=(sess['accountId'], kb_id, sess['key'], False), daemon=True).start()
    resp = {'added': len(new_files)}
    if rejected or already:
        resp['rejected'] = rejected + already
    return _kb_ok(resp)


# POST /kb/<id>/upload-files - receive browser drag & drop files
@app.route('/kb/<kb_id>/upload-files', methods=['POST', 'OPTIONS'])
@_kb_route
def kb_upload_files(sess, kb_id):
    try: body = request.get_json(force=True, silent=True) or {}
    except Exception: body = {}
    files = body.get('files') or []
    if not isinstance(files, list) or not files:
        return _kb_error('Please provide at least one file.')
    if len(files) > MAX_KB_FILES:
        return _kb_error(f'Too many files (maximum {MAX_KB_FILES}).')
    if _kb_progress.get(kb_id, {}).get('status') == 'indexing':
        return _kb_error('Already indexing - please wait for it to finish first.', 409)

    # Validate ownership before accepting bytes, so an invalid id cannot
    # leave unreferenced uploaded files behind.
    registry = _load_kb_registry(sess)
    if not any(k.get('id') == kb_id for k in registry['knowledgeBases']):
        return _kb_error('Knowledge base not found.', 404)

    upload_dir = os.path.join(_account_dir(sess['accountId']) or '', 'kb_uploads', kb_id)
    if not upload_dir or not os.path.realpath(upload_dir).startswith(os.path.realpath(_account_dir(sess['accountId']) or '') + os.sep):
        return _kb_error('Unable to prepare upload storage.', 500)
    os.makedirs(upload_dir, exist_ok=True)
    stored, rejected = [], []
    for item in files:
        name = os.path.basename(str((item or {}).get('name') or ''))
        ext = os.path.splitext(name)[1].lower()
        encoded = (item or {}).get('dataBase64') or ''
        if not name or ext not in KB_SUPPORTED_EXT:
            rejected.append(name or 'unnamed file')
            continue
        try:
            data = base64.b64decode(encoded, validate=True)
        except Exception:
            rejected.append(name)
            continue
        if not data or len(data) > MAX_KB_FILE_SIZE:
            rejected.append(name)
            continue
        safe_name = re.sub(r'[^A-Za-z0-9._ -]', '_', name).strip(' .') or ('upload' + ext)
        target = os.path.join(upload_dir, os.urandom(6).hex() + '_' + safe_name)
        try:
            with open(target, 'wb') as f:
                f.write(data)
            stored.append(target)
        except OSError:
            rejected.append(name)

    with _store_lock:
        registry = _load_kb_registry(sess)
        entry = next((k for k in registry['knowledgeBases'] if k.get('id') == kb_id), None)
        if not entry:
            return _kb_error('Knowledge base not found.', 404)
        existing = set(entry.get('fileList') or [])
        new_files = [p for p in stored if p not in existing]
        entry.setdefault('fileList', []).extend(new_files)
        if new_files:
            entry['indexState'] = {'status': 'pending', 'fileCount': 0, 'chunkCount': 0, 'lastIndexed': None}
        _save_kb_registry(sess, registry)
    if new_files:
        # Publish state before launching the worker so the frontend's first
        # refresh reliably starts its progress polling.
        _kb_progress[kb_id] = {'status': 'pending', 'done': 0, 'total': 0, 'error': None}
        threading.Thread(target=_kb_run_index, args=(sess['accountId'], kb_id, sess['key'], False), daemon=True).start()
    return _kb_ok({'added': len(new_files), 'rejected': rejected})


@app.before_request
def check_origin():
    if request.path.startswith(('/proxy/', '/store', '/agent', '/kb/', '/chatgpt/', '/auth/callback')):
        origin = request.headers.get('Origin', '')
        host   = request.headers.get('Host', '')
        if origin and origin not in ALLOWED_ORIGINS:
            return Response('{"error":"Origin not allowed."}',
                            403, content_type='application/json')
        if host and not (host.startswith('localhost:') or host.startswith('127.0.0.1:')):
            return Response('{"error":"Host not allowed."}',
                            403, content_type='application/json')

# Private IP ranges (SSRF protection), three tiers:
#  - LOOPBACK_NETWORKS: same machine only, always allowed (local LM
#    Studio/Ollama/vLLM).
#  - ALWAYS_BLOCKED_NETWORKS: never reachable - cloud metadata endpoints and
#    reserved/broadcast ranges, no legitimate LAN use case.
#  - LAN_NETWORKS: private/local ranges (RFC1918, link-local, IPv6 ULA,
#    CGNAT), blocked by default, unlockable per-provider via
#    "kic_lan_confirm" after the user double-confirms in the Provider editor.
LOOPBACK_NETWORKS = [
    ipaddress.ip_network('127.0.0.0/8'), ipaddress.ip_network('::1/128'),
]
ALWAYS_BLOCKED_NETWORKS = [
    ipaddress.ip_network('169.254.169.254/32'),  # cloud metadata (AWS/GCP/Azure/...)
    ipaddress.ip_network('0.0.0.0/8'),     ipaddress.ip_network('192.0.0.0/24'),
    ipaddress.ip_network('198.18.0.0/15'), ipaddress.ip_network('198.51.100.0/24'),
    ipaddress.ip_network('203.0.113.0/24'),ipaddress.ip_network('240.0.0.0/4'),
    ipaddress.ip_network('255.255.255.255/32'),
    ipaddress.ip_network('::/128'),        ipaddress.ip_network('2002::/16'),
    ipaddress.ip_network('100::/64'),      ipaddress.ip_network('64:ff9b::/96'),
]
LAN_NETWORKS = [
    ipaddress.ip_network('10.0.0.0/8'),    ipaddress.ip_network('172.16.0.0/12'),
    ipaddress.ip_network('192.168.0.0/16'),ipaddress.ip_network('169.254.0.0/16'),
    ipaddress.ip_network('100.64.0.0/10'), ipaddress.ip_network('fc00::/7'),
    ipaddress.ip_network('fe80::/10'),
]

def _resolve_all_ips(hostname):
    try:
        socket.setdefaulttimeout(5)
        return [i[4][0] for i in socket.getaddrinfo(hostname, None)]
    except Exception: return []
    finally: socket.setdefaulttimeout(None)

def _classify_ip(addr):
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    if any(addr in net for net in LOOPBACK_NETWORKS): return 'loopback'
    if any(addr in net for net in ALWAYS_BLOCKED_NETWORKS): return 'blocked'
    if any(addr in net for net in LAN_NETWORKS): return 'lan'
    return 'public'

def classify_host(host):
    """Classify a hostname or IP as 'loopback' | 'blocked' | 'lan' | 'public'
    | 'unresolvable', returning (class, ip) - the specific resolved IP the
    decision is based on. For hostnames, every resolved address is checked
    and the most restrictive class wins."""
    try:
        ipaddress.ip_address(host)
        ips = [host]
    except ValueError:
        ips = _resolve_all_ips(host)
    if not ips: return 'unresolvable', None
    classified = []
    for ip_str in ips:
        try: classified.append((ip_str, _classify_ip(ipaddress.ip_address(ip_str))))
        except ValueError: return 'blocked', None
    classes = {c for _, c in classified}
    if 'blocked' in classes: return 'blocked', None
    if 'lan' in classes:
        pin = next(ip for ip, c in classified if c == 'lan')
        return 'lan', pin
    if classes == {'loopback'}:
        return 'loopback', classified[0][0]
    if 'loopback' in classes:  # mixed loopback+public - treat as needing confirmation, be safe
        pin = next(ip for ip, c in classified if c == 'loopback')
        return 'lan', pin
    pin = next(ip for ip, c in classified if c == 'public')
    return 'public', pin

def is_allowed(target_url, method='GET', confirmed=False):
    # No domain allowlist - users can point POST at any custom endpoint.
    # SSRF protection: http/https only, tiered check on the address (above).
    # Returns (ok, reason, needs_confirm, pinned_ip); the caller MUST
    # connect to pinned_ip (see _pin_dns below), or a changed DNS answer
    # (rebinding) could steer the request elsewhere.
    try: parsed = urlparse(target_url)
    except Exception: return False, 'Invalid URL', False, None
    if parsed.scheme not in ('http', 'https'): return False, 'HTTP/HTTPS only', False, None
    host = parsed.hostname or ''
    if not host: return False, 'No hostname', False, None
    # Fast-path for the exact strings the app has always used for "this
    # machine" - keeps prior behavior even if DNS is weird; no pinning
    # needed since these always resolve locally.
    if host in ('localhost', '127.0.0.1', '::1'):
        return True, '', False, None

    cls, pin = classify_host(host)
    if cls == 'unresolvable':
        return False, 'Host could not be resolved', False, None
    if cls == 'blocked':
        return False, 'This address is not allowed (reserved/blocked range).', False, None
    if cls == 'loopback':
        return True, '', False, pin
    if cls == 'lan':
        if not confirmed:
            return False, 'Local-network address - confirm it in the API panel first.', True, None
        return True, '', False, pin
    return True, '', False, pin  # public

# DNS pinning (closes the SSRF check's DNS-rebinding gap): is_allowed()
# vets the hostname's IP, but the real connection resolves it again - a
# low-TTL answer could point elsewhere. Pins socket.getaddrinfo() to the
# already-vetted address for the request's duration.
#
# Uses thread-local state, not a global save/restore swap: waitress serves
# multiple worker threads, and concurrent global swaps would race.
_dns_pin = threading.local()
_real_getaddrinfo = socket.getaddrinfo

def _pinned_getaddrinfo(host, port, *args, **kwargs):
    if host == getattr(_dns_pin, 'host', None):
        pinned = _dns_pin.ip
        addresses = (pinned,) if isinstance(pinned, str) else pinned
        return [(socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', (ip, port, 0, 0)) if ':' in ip else
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', (ip, port)) for ip in addresses]
    return _real_getaddrinfo(host, port, *args, **kwargs)

socket.getaddrinfo = _pinned_getaddrinfo

@contextlib.contextmanager
def _pin_dns(host, ip):
    """Pin `host` to `ip` for the current thread for the duration of the
    'with' block. No-op if ip is None (nothing to pin - e.g. the
    localhost/127.0.0.1/::1 fast path, which needs no rebinding protection)."""
    if not ip:
        yield
        return
    prev_host, prev_ip = getattr(_dns_pin, 'host', None), getattr(_dns_pin, 'ip', None)
    _dns_pin.host, _dns_pin.ip = host, ip
    try:
        yield
    finally:
        _dns_pin.host, _dns_pin.ip = prev_host, prev_ip

# Rate-Limiting
_rate_data = defaultdict(lambda: {'count': 0, 'reset': 0.0})
_rate_lock = threading.Lock()
RATE_LIMIT = 120; RATE_WINDOW = 60.0
_CLEANUP_EVERY = 300; _last_cleanup = time.monotonic()

def check_rate_limit(ip):
    global _last_cleanup
    now = time.monotonic()
    with _rate_lock:
        if now - _last_cleanup > _CLEANUP_EVERY:
            for k in [k for k, v in _rate_data.items() if now > v['reset']]:
                del _rate_data[k]
            _last_cleanup = now
        d = _rate_data[ip]
        if now > d['reset']: d['count'] = 0; d['reset'] = now + RATE_WINDOW
        d['count'] += 1
        return d['count'] <= RATE_LIMIT

# CORS + Security Headers
CORS_HEADERS = {
    'Access-Control-Allow-Origin':  f'http://localhost:{port}',
    'Access-Control-Allow-Methods': 'GET, POST, PUT, DELETE, OPTIONS',
    'Access-Control-Allow-Headers': (
        'Authorization, Content-Type, x-api-key, '
        'X-Subscription-Token, xi-api-key, '
        'anthropic-version, anthropic-dangerous-direct-browser-access, '
        'HTTP-Referer, X-Title, '
        'Ocp-Apim-Subscription-Key'           # Bing Search API
    ),
}
# The app consumes upstream data via fetch. Never serve an executable
# resource or propagate upstream browser directives on the app's origin.
_PROXY_TYPES = {
    'application/json', 'application/x-ndjson', 'application/ndjson',
    'text/event-stream', 'text/plain', 'application/octet-stream',
    'audio/mpeg', 'audio/mp3', 'audio/ogg', 'audio/wav', 'audio/x-wav',
    'audio/webm', 'audio/aac', 'audio/flac', 'audio/mp4', 'audio/pcm',
}
_PROXY_CSP = "sandbox; default-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
SECURITY_HEADERS = {
    'X-Content-Type-Options': 'nosniff',
    'X-Frame-Options': 'DENY',
    'Referrer-Policy': 'no-referrer',
    'X-DNS-Prefetch-Control': 'off',
    'Strict-Transport-Security': 'max-age=31536000; includeSubDomains',
    'Content-Security-Policy': (
        # Actual enforced policy - the <meta> CSP in kiconnect.html is kept
        # in sync but this header wins if they disagree. No 'unsafe-inline'
        # needed since former inline scripts now live in separate files.
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "connect-src 'self' https://api.anthropic.com https://api.openai.com "
        "https://chat.kiconnect.nrw https://openrouter.ai "
        "https://api.mistral.ai https://generativelanguage.googleapis.com "
        "https://texttospeech.googleapis.com "
        "https://api.x.ai https://api.groq.com "
        "https://api.deepseek.com https://api.minimax.io "
        "https://api.z.ai https://api.moonshot.ai "
        "https://api.elevenlabs.io "
        "https://api.search.brave.com https://html.duckduckgo.com "
        "https://lite.duckduckgo.com https://api.qwant.com https://search.yahoo.com "
        "https://www.startpage.com https://www.googleapis.com https://api.bing.microsoft.com "
        "https://api.mojeek.com https://yandex.com "
        "https://api.langsearch.com "
        "https://searx.be https://searxng.world https://search.bus-hit.me "
        "https://searx.tiekoetter.com https://search.sapti.me https://searx.prvcy.eu "
        "https://searx.fmac.xyz https://search.ononoki.org; "
        "img-src 'self' data: blob:; "
        # TTS providers return audio bytes played back via
        # `new Audio(URL.createObjectURL(blob))` — needs media-src to allow
        # blob:, or playback is silently blocked by default-src 'self'.
        "media-src 'self' blob:; "
        "font-src 'self'; "
        "worker-src 'self' blob:; "
        "frame-src 'none'; object-src 'none'; base-uri 'self';"
    ),
    'Permissions-Policy': (
        'geolocation=(), camera=(), '
        'payment=(), usb=(), magnetometer=(), gyroscope=()'
    ),
}

@app.after_request
def add_security_headers(response):
    for k, v in CORS_HEADERS.items():   response.headers[k] = v
    for k, v in SECURITY_HEADERS.items(): response.headers[k] = v
    if request.path.startswith(('/proxy/', '/store', '/agent/', '/kb/', '/chatgpt/', '/auth/')):
        response.headers['Cache-Control'] = 'no-store'
    if request.path.startswith('/proxy/'):
        response.headers['Content-Security-Policy'] = _PROXY_CSP
    return response

# Statische Dateien
if STATIC_DIR not in sys.path:
    sys.path.insert(0, STATIC_DIR)  # Windows embeddable Python omits the script directory.
from agent_runs import Denied, loopback_model_addresses, register_agent_runs, revoke_project
from agent_policy import CLARIFICATION_TOOL, allows_clarification_tool, offered as agent_tool_offered
from chatgpt_provider import register_chatgpt
_live_agent_run = register_agent_runs(
    app, _agent_authed, _agent_ok, _agent_error, _agent_session_lock,
    _load_agent_registry, _save_agent_registry, _project_root_for_id,
    lambda root, path: _safe_rel_path(root, path, check_ancestors=True),
    AGENT_IGNORE_DIRS, _atomic_write, _agent_sessions)

def _check_agent_transfer(endpoint, body, connection=''):
    token = request.headers.get('X-Agent-Run')
    purpose = request.headers.get('X-Agent-Purpose')
    if token is None and purpose is None:
        return
    with _agent_session_lock:
        sess = _agent_session_or_401()
        if not sess:
            raise Denied('inactive_run', 401)
        run = _live_agent_run(sess, token)
        target = run['targets'].get(purpose)
        if (request.method != 'POST' or not target or target['endpoint'] != endpoint or
                target.get('connection', '') != connection or not isinstance(body, dict) or
                body.get('model') != target['model'] or not isinstance(body.get('messages'), list)):
            raise Denied('invalid_recipient')
        messages = body['messages']
        if purpose == 'planner':
            if (run['scope']['mode'] != 'edit' or run.get('planner_sent') or body.get('tools') or
                    any(not isinstance(msg, dict) or msg.get('role') not in ('user', 'system') or
                        not isinstance(msg.get('content'), str) for msg in messages) or
                    [msg['role'] for msg in messages] not in (['user'], ['system', 'user'])):
                raise Denied('invalid_recipient')
            run['planner_sent'] = True
            return
        if run['scope']['direct'] and run.get('main_sent'):
            raise Denied('invalid_recipient')
        tools = body.get('tools', [])
        if not isinstance(tools, list) or len(tools) > 32:
            raise Denied('invalid_recipient')
        for tool in tools:
            description = tool.get('function', tool) if isinstance(tool, dict) else None
            if not isinstance(description, dict):
                raise Denied('invalid_recipient')
            name = description.get('name')
            if name == CLARIFICATION_TOOL['name']:
                allowed = allows_clarification_tool(tool, run['scope'])
            else:
                allowed = agent_tool_offered(name, run['scope'])
            if not allowed:
                raise Denied('invalid_recipient')
        if 'attachments' not in target['categories']:
            for msg in messages:
                content = msg.get('content') if isinstance(msg, dict) else None
                if isinstance(content, list) and any(isinstance(part, dict) and
                   part.get('type') in ('document', 'file', 'image', 'image_url', 'input_file', 'input_image') for part in content):
                    raise Denied('invalid_recipient')
        run['main_sent'] = True
        return target.get('loopbackOnly', False)

_cancel_chatgpt_session = register_chatgpt(
    app, _agent_session_or_401, _load_encrypted_registry, _save_encrypted_registry,
    _store_lock, DATA_DIR, _atomic_write, _check_agent_transfer)

@app.route('/')
def index():
    return send_from_directory(STATIC_DIR, 'kiconnect.html')

@app.route('/<path:filename>')
def static_files(filename):
    safe_path = os.path.realpath(os.path.join(STATIC_DIR, filename))
    if not safe_path.startswith(STATIC_DIR + os.sep):
        abort(404)
    # Validate the resolved path, including junction and symlink targets.
    relative = os.path.relpath(safe_path, STATIC_DIR).replace(os.sep, '/')
    if relative not in {'kiconnect.html', 'kiconnect.css', 'kiconnect-languages-i18n.js',
                        'kiconnect-mathjax-config.js'} and not relative.startswith(('_js/', '_lang/', '_render/')):
        abort(404)
    return send_from_directory(STATIC_DIR, relative)

# Proxy
@app.route('/proxy/<path:target>', methods=['GET', 'POST', 'OPTIONS'])
def proxy(target):
    if request.method == 'OPTIONS':
        return Response('', 204, headers={**CORS_HEADERS, **SECURITY_HEADERS})
    return _proxy_request(target)

def _proxy_request(target_url):
    client_ip = request.remote_addr or '0.0.0.0'
    if not check_rate_limit(client_ip):
        return Response('{"error":"Too many requests - please wait a moment."}',
                        429, content_type='application/json')
    try: target_url = unquote(target_url)
    except Exception: pass

    # "kic_lan_confirm=1" is a marker the frontend appends to the proxy URL
    # for an address double-confirmed in the Provider editor. Strip it
    # before forwarding so it never reaches the upstream API.
    fwd_params = request.args.copy()
    lan_confirmed = fwd_params.pop('kic_lan_confirm', None) == '1'
    loopback_only = False
    if request.headers.get('X-Agent-Run') is not None or request.headers.get('X-Agent-Purpose') is not None:
        try:
            if fwd_params:
                raise Denied('invalid_recipient')
            loopback_only = _check_agent_transfer(target_url, request.get_json(silent=True))
        except Denied as exc:
            return _agent_error(exc.reason, exc.status)

    ok, reason, needs_confirm, pinned_ip = is_allowed(target_url, request.method, confirmed=lan_confirmed)
    if not ok:
        print(f'  blocked [{reason}]')
        status = 428 if needs_confirm else 403
        body = json.dumps({'error': reason, 'code': 'lan_confirm_required' if needs_confirm else 'blocked'})
        return Response(body, status, content_type='application/json')
    if loopback_only:
        pinned_ip = loopback_model_addresses(target_url)
        if not pinned_ip:
            return _agent_error('invalid_recipient', 403)

    ALLOWED_REQ_HEADERS = {
        'authorization','content-type','x-api-key',
        'x-subscription-token',
        'xi-api-key',                          # ElevenLabs TTS auth
        'anthropic-version','anthropic-dangerous-direct-browser-access','anthropic-beta',
        'accept','http-referer','x-title','origin',
        'ocp-apim-subscription-key',          # Bing Search API
        'user-agent',                          # Search engines (browser can't send it, proxy injects below)
        'referer','accept-language','sec-fetch-site','sec-fetch-mode','sec-fetch-dest',
    }
    fwd_headers = {k: v for k, v in request.headers if k.lower() in ALLOWED_REQ_HEADERS}
    # Inject a browser-like User-Agent when none is present - required by DuckDuckGo,
    # Bing, Brave etc. (browsers cannot set User-Agent in fetch, so the proxy must do it)
    if not any(k.lower() == 'user-agent' for k in fwd_headers):
        fwd_headers['User-Agent'] = (
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
            'AppleWebKit/537.36 (KHTML, like Gecko) '
            'Chrome/124.0.0.0 Safari/537.36'
        )
    fwd_headers.setdefault('Accept-Language', 'de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7')
    fwd_headers.setdefault('Accept', 'text/html,application/xhtml+xml,application/xml;q=0.9,application/json;q=0.8,*/*;q=0.7')
    if 'http-referer' in {k.lower() for k in fwd_headers} and not any(k.lower() == 'referer' for k in fwd_headers):
        for k, v in list(fwd_headers.items()):
            if k.lower() == 'http-referer':
                fwd_headers['Referer'] = v
                break
    body = request.get_data()
    if len(body) > MAX_BODY_SIZE:
        return Response('{"error":"Request body too large."}', 413, content_type='application/json')

    print(f'  -> {request.method:6s}')
    target_host = urlparse(target_url).hostname or ''
    try:
        # Pinned to the exact IP is_allowed() already vetted above - see
        # _pin_dns()/_pinned_getaddrinfo() for why this matters.
        options = dict(method=request.method, url=target_url, headers=fwd_headers,
                       data=body, params=fwd_params, stream=True,
                       timeout=(10, 180), verify=True, allow_redirects=False)
        with _pin_dns(target_host, pinned_ip):
            if loopback_only:
                # The local transfer must stay on loopback even if the
                # proxy process inherited HTTP_PROXY or HTTPS_PROXY.
                with requests.Session() as session:
                    session.trust_env = False
                    upstream = session.request(**options)
            else:
                upstream = requests.request(**options)
        media_type = upstream.headers.get('Content-Type', '').partition(';')[0].strip().lower()
        resp_headers = {'Content-Type': media_type if media_type in _PROXY_TYPES else 'text/plain; charset=utf-8'}
        if media_type in ('text/html', 'application/xhtml+xml'):
            # Preserve the parser hint for HTML fragments without a root tag.
            resp_headers['X-KiConnect-Page'] = 'html'
        is_event_stream = media_type == 'text/event-stream'
        if is_event_stream:
            resp_headers['X-Accel-Buffering'] = 'no'

        def generate():
            try:
                # Small SSE reads avoid waiting for 8 KiB of upstream data
                # before forwarding the first tokens to the browser.
                for chunk in upstream.iter_content(chunk_size=256 if is_event_stream else 8192):
                    if chunk: yield chunk
            except Exception as e:
                print(f'  Stream error: {type(e).__name__}')

        print(f'  <- {upstream.status_code}')
        response = Response(generate(), status=upstream.status_code, headers=resp_headers)
        response.call_on_close(upstream.close)
        return response

    except requests.exceptions.SSLError:
        return Response('{"error":"SSL certificate invalid."}', 502, content_type='application/json')
    except requests.exceptions.ConnectionError:
        return Response('{"error":"Target server unreachable."}', 502, content_type='application/json')
    except requests.exceptions.Timeout:
        return Response('{"error":"API did not respond (timeout)."}', 504, content_type='application/json')
    except Exception as e:
        print(f'  Error: {type(e).__name__}')
        return Response('{"error":"Internal proxy error."}', 500, content_type='application/json')


if __name__ == '__main__':
    try:
        from waitress import serve
    except ImportError:
        print('[ERROR] waitress not installed. Run: pip install waitress')
        sys.exit(1)

    W = 89   # Frame len
    IW = W - 4  # Inner frame content width (68) — muss zur Randbreite von 6 passen

    def line(text=''):
        print('║ ' + text.ljust(W) + ' ║')

    def iline(text=''):
        print('║   ' + text.ljust(IW) + '   ║')

    print('╔' + '═' * (W + 2) + '╗')
    line('KI Connect - CORS-Proxy + Storage-Server (Waitress)')
    print('╠' + '═' * (W + 2) + '╣')
    line(f'Running on: http://localhost:{port}   Data dir: ./datas/')
    line()
    line('Storage-API (localhost only):')
    line('  GET/PUT        /store/           Account registry')
    line('  GET            /store/<id>       Keys list')
    line('  GET/PUT/DELETE /store/<id>/<k>   Data read/write')
    line()
    line('Agent-API (per-account encrypted project registry,requires an unlocked session):')
    print('║  ┌' + '─' * IW + '┐  ║')
    iline('POST     /agent/session/unlock|lock|rekey Unlock/drop/rekey session')
    iline('GET      /agent/browse                   Browse OS folders (+files=1 to list files)')
    iline('GET/POST /agent/projects                 List/register project')
    iline('DELETE   /agent/projects/<id>            Unregister (keeps files)')
    iline('PUT      /agent/projects/<id>/shell|path Toggle shell / change path')
    iline('POST     /agent/exec/<id>                Run shell command')
    iline('GET      /agent/tree|search/<id>         File listing / text search')
    iline('GET/PUT/DELETE /agent/file/<id>/<p>      Read/write/delete file')
    iline('POST/DELETE /agent/dir/<id>/<p>          Create/delete folder')
    iline('POST     /agent/move/<id>                Move/rename')
    iline('POST     /agent/copy/<id>                Copy (leaves original)')
    print('║  └' + '─' * IW + '┘  ║')
    line()
    line('Knowledge-Base API (RAG - reuses the Agent session above):')
    print('║  ┌' + '─' * IW + '┐  ║')
    iline('POST     /kb/create                      Register folder or file list, start indexing')
    iline('GET      /kb/list                        List knowledge bases')
    iline('GET      /kb/<id>/status                 Indexing progress')
    iline('POST     /kb/<id>/reindex                Re-index (full, v1)')
    iline('POST     /kb/<id>/add-files              Add individual files (incremental)')
    iline('DELETE   /kb/<id>                        Unregister (keeps files)')
    iline('POST     /kb/<id>/search                 Top-k similarity search')
    iline('PATCH    /kb/<id>/settings               Embedding/chunking config')
    print('║  └' + '─' * IW + '┘  ║')
    line()
    line('Proxy allowlist: anthropic, openai, openrouter, mistral, googleapis, x.ai, groq, z.ai,')
    line('                 deepseek, minimax,  moonshot, kiconnect.nrw, < custom >')
    line('Search: brave, duckduckgo, qwant, yahoo, startpage, google, bing,mojeek, yandex, searxng,')
    line('        langsearch')
    line()
    line('Stop: Ctrl+C')
    print('╚' + '═' * (W + 2) + '╝')

    threading.Timer(1.2, lambda: webbrowser.open(f'http://localhost:{port}')).start()
    serve(app, host='127.0.0.1', port=port, threads=8, channel_timeout=120, cleanup_interval=10)
