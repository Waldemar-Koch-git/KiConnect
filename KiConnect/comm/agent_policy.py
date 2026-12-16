"""Stateless project-agent policy. Resource identity is checked by the proxy."""

import json
from pathlib import Path
import re


CATALOG = json.loads((Path(__file__).parent / '_js' / 'agent-tool-policy.json').read_text(encoding='utf-8'))
CLARIFICATION_TOOL = json.loads((Path(__file__).parent / '_js' / 'chat' / 'clarification-tool.json').read_text(encoding='utf-8'))
DISABLED = {'web', 'shell', 'git-wide', 'checkpoint'}
WRITES = {'write', 'edit', 'delete', 'mkdir', 'rmdir', 'move', 'copy', 'git-restore'}
DESTRUCTIVE = {'delete', 'rmdir', 'move', 'git-restore'}
INVALID_PART = re.compile(r'[ .]$|[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069:<>|?*"]')
WINDOWS_DEVICE = re.compile(r'^(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])(?:\.|$)', re.I | re.ASCII)


def allows_clarification_tool(tool, scope):
    """Allow the presentation-only definition on model transport, never as an action."""
    if scope.get('direct'):
        return False
    if tool.get('type') == 'function':
        return tool == {'type': 'function', 'function': CLARIFICATION_TOOL}
    expected = {'name': CLARIFICATION_TOOL['name'], 'description': CLARIFICATION_TOOL['description'],
                'input_schema': CLARIFICATION_TOOL['parameters']}
    return {key: value for key, value in tool.items() if key != 'cache_control'} == expected


def utf8_size(value):
    try:
        return len(value.encode('utf-8'))
    except UnicodeEncodeError:
        return float('inf')


def normalize_project_path(path):
    if not isinstance(path, str) or utf8_size(path) > 1024:
        return None
    if path == '.':
        return path
    parts = path.replace('\\', '/').split('/')
    if any(not part or part == '.' or INVALID_PART.search(part) or
           part.lower() == '.git' or WINDOWS_DEVICE.match(part) for part in parts):
        return None
    return '/'.join(parts)


def valid(schema, value):
    if 'enum' in schema and not any(type(value) is type(item) and value == item for item in schema['enum']):
        return False
    kind = schema['type']
    if kind == 'object':
        properties = schema['properties']
        return (isinstance(value, dict) and all(key in value for key in schema.get('required', [])) and
                all(key in properties and valid(properties[key], item) for key, item in value.items()))
    if kind == 'array':
        return (isinstance(value, list) and schema['minItems'] <= len(value) <= schema['maxItems'] and
                all(valid(schema['items'], item) for item in value))
    if kind == 'string':
        return isinstance(value, str) and len(value) >= schema['minLength'] and utf8_size(value) <= schema['maxLength']
    if kind == 'integer':
        return (type(value) in (int, float) and schema['minimum'] <= value <= schema['maximum']
                and int(value) == value)
    if kind == 'boolean':
        return type(value) is bool
    return False


def covers(files, dirs, path):
    return path in files or any(base == '.' or path == base or path.startswith(base + '/') for base in dirs)


def valid_scope(scope):
    if (not isinstance(scope, dict) or scope.get('mode') not in ('analyze', 'edit')
            or scope.get('access') not in ('simulate', 'confirm', 'auto')):
        return False
    for key in ('read', 'readDirs', 'write', 'writeDirs'):
        values = scope.get(key)
        if (not isinstance(values, list) or len(values) > 32 or
                any(not isinstance(path, str) or path != normalize_project_path(path) or
                    (path == '.' and not key.endswith('Dirs')) for path in values)):
            return False
    return (all(type(scope.get(key)) is bool for key in ('automatic', 'git', 'checkpoints')) and
            all(key not in scope or type(scope[key]) is bool for key in ('direct', 'suspicious')))


def _available(name, scope):
    if not valid_scope(scope) or scope.get('direct') or not isinstance(name, str) or name not in CATALOG:
        return False
    effect = CATALOG[name]['effect']
    if effect in DISABLED:
        return False
    if effect == 'display':
        return True
    if effect == 'folder':
        return bool(scope['readDirs'])
    if effect == 'read':
        return bool(scope['read'] or scope['readDirs'])
    if effect == 'git-read':
        return scope['git'] and _available('read_file', scope)
    if effect == 'git-restore' and not scope['git']:
        return False
    return (scope['mode'] == 'edit' and bool(scope['write'] or scope['writeDirs']) and
            (not scope['checkpoints'] or scope['access'] == 'simulate'))


def offered(name, scope):
    if not _available(name, scope):
        return False
    effect = CATALOG[name]['effect']
    return (scope['access'] != 'auto' or effect not in WRITES or
            (scope['automatic'] and not scope.get('suspicious') and effect not in DESTRUCTIVE))


def decide_tool(name, args, scope):
    def deny(reason):
        return 'deny', reason

    if not valid_scope(scope):
        return deny('inactive_run')
    if not isinstance(name, str) or name not in CATALOG:
        return deny('unknown_tool')
    effect, schema = (CATALOG[name][key] for key in ('effect', 'parameters'))
    if (not valid(schema, args) or utf8_size(json.dumps(args, ensure_ascii=False, separators=(',', ':'))) > 1048576 or
            (name == 'edit_file' and (('edits' in args) == ('old_str' in args) or
                                      ('edits' in args and 'new_str' in args))) or
            ('startLine' in args and 'endLine' in args and args['startLine'] > args['endLine'])):
        return deny('invalid_arguments')
    if effect in WRITES and scope['mode'] == 'edit' and scope['checkpoints'] and scope['access'] != 'simulate':
        return deny('checkpoints_required')
    if not _available(name, scope):
        return deny('tool_disabled')
    items = args.get('items', [args] if 'from' in args else [])
    if 'files' in args:
        paths = [file['path'] for file in args['files']]
    else:
        paths = args.get('paths', [args['path']] if 'path' in args else [])
    if effect == 'git-restore' and not paths:
        return deny('invalid_arguments')
    if any(not normalize_project_path(path) or (path == '.' and effect != 'folder')
           for path in paths + [item[key] for item in items for key in ('from', 'to')]):
        return deny('invalid_path')
    read_paths = paths if effect in {'folder', 'read', 'git-read', 'edit'} else []
    read_paths = read_paths + [item['from'] for item in items]
    write_paths = paths + [item['to'] for item in items] + ([item['from'] for item in items] if effect == 'move' else [])
    if (any(not covers([] if effect == 'folder' else scope['read'], scope['readDirs'], normalize_project_path(path))
            for path in read_paths) or
            (effect in WRITES and any(not covers(scope['write'], scope['writeDirs'], normalize_project_path(path))
                                      for path in write_paths))):
        return deny('outside_scope')
    if effect not in WRITES:
        return 'allow', 'permitted'
    if scope['access'] == 'simulate':
        return 'simulate', 'simulation'
    if scope['access'] == 'confirm':
        return 'confirm', 'confirmation_required'
    if not scope['automatic']:
        return deny('autonomy_opt_in')
    if effect in DESTRUCTIVE or any(item.get('overwrite') for item in items) or scope.get('suspicious'):
        return deny('manual_review_required')
    return 'allow', 'permitted'
