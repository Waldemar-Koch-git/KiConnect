import catalog from './agent-tool-policy.json' with { type: 'json' };

export { catalog };

const disabled = new Set(['web', 'shell', 'git-wide', 'checkpoint']);
const writes = new Set(['write', 'edit', 'delete', 'mkdir', 'rmdir', 'move', 'copy', 'git-restore']);
const destructive = new Set(['delete', 'rmdir', 'move', 'git-restore']);
const encoder = new TextEncoder();

export function normalizeProjectPath(path) {
  if (typeof path !== 'string' || !path.isWellFormed() || encoder.encode(path).length > 1024) return null;
  if (path === '.') return path;
  const parts = path.replaceAll('\\', '/').split('/');
  if (parts.some(part => !part || part === '.' || /[ .]$|[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069:<>|?*"]/u.test(part) ||
      /^\.git$/i.test(part) || /^(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])(?:\.|$)/i.test(part))) return null;
  return parts.join('/');
}

function valid(schema, value) {
  if (schema.enum && !schema.enum.includes(value)) return false;
  switch (schema.type) {
    case 'object':
      return !!value && typeof value === 'object' && !Array.isArray(value) &&
        (schema.required || []).every(key => Object.hasOwn(value, key)) &&
        Object.entries(value).every(([key, item]) => Object.hasOwn(schema.properties, key) && valid(schema.properties[key], item));
    case 'array':
      return Array.isArray(value) && value.length >= schema.minItems && value.length <= schema.maxItems &&
        value.every(item => valid(schema.items, item));
    case 'string':
      return typeof value === 'string' && value.isWellFormed() &&
        encoder.encode(value).length <= schema.maxLength && value.length >= schema.minLength;
    case 'integer':
      return Number.isInteger(value) && value >= schema.minimum && value <= schema.maximum;
    case 'boolean':
      return typeof value === 'boolean';
    default:
      return false;
  }
}

export function covers(filePaths, dirs, path) {
  return filePaths.includes(path) || dirs.some(dir => dir === '.' || path === dir || path.startsWith(dir + '/'));
}

function validScope(scope) {
  return scope && ['analyze', 'edit'].includes(scope.mode) && ['simulate', 'confirm', 'auto'].includes(scope.access) &&
    ['read', 'readDirs', 'write', 'writeDirs'].every(key => Array.isArray(scope[key]) && scope[key].length <= 32 &&
      scope[key].every(path => typeof path === 'string' && path === normalizeProjectPath(path) &&
        (path !== '.' || key.endsWith('Dirs')))) &&
    ['automatic', 'git', 'checkpoints'].every(key => typeof scope[key] === 'boolean') &&
    ['direct', 'suspicious'].every(key => !Object.hasOwn(scope, key) || typeof scope[key] === 'boolean');
}

function available(name, scope) {
  if (!validScope(scope) || scope.direct || typeof name !== 'string' || !Object.hasOwn(catalog, name)) return false;
  const { effect } = catalog[name];
  if (disabled.has(effect)) return false;
  if (effect === 'display') return true;
  if (effect === 'folder') return scope.readDirs.length > 0;
  if (effect === 'read') return scope.read.length + scope.readDirs.length > 0;
  if (effect === 'git-read') return scope.git && available('read_file', scope);
  if (effect === 'git-restore' && !scope.git) return false;
  return scope.mode === 'edit' && scope.write.length + scope.writeDirs.length > 0 &&
    (!scope.checkpoints || scope.access === 'simulate');
}

export function isWriteTool(name) {
  return writes.has(catalog[name]?.effect);
}

export function offered(name, scope) {
  if (!available(name, scope)) return false;
  const { effect } = catalog[name];
  return scope.access !== 'auto' || !writes.has(effect) ||
    (scope.automatic && !scope.suspicious && !destructive.has(effect));
}

export function decideTool(name, args, scope) {
  const deny = reason => ({ decision: 'deny', reason });
  if (!validScope(scope)) return deny('inactive_run');
  if (typeof name !== 'string' || !Object.hasOwn(catalog, name)) return deny('unknown_tool');
  const { effect, parameters } = catalog[name];
  if (!valid(parameters, args) || encoder.encode(JSON.stringify(args)).length > 1048576 ||
      (name === 'edit_file' && (Object.hasOwn(args, 'edits') === Object.hasOwn(args, 'old_str') ||
        (args.edits && Object.hasOwn(args, 'new_str')))) ||
      (args.startLine && args.endLine && args.startLine > args.endLine)) return deny('invalid_arguments');
  if (writes.has(effect) && scope.mode === 'edit' && scope.checkpoints && scope.access !== 'simulate') return deny('checkpoints_required');
  if (!available(name, scope)) return deny('tool_disabled');
  const items = args.items || (args.from ? [args] : []);
  const paths = args.paths || args.files?.map(file => file.path) || (Object.hasOwn(args, 'path') ? [args.path] : []);
  if (effect === 'git-restore' && !paths.length) return deny('invalid_arguments');
  if ([...paths, ...items.flatMap(item => [item.from, item.to])].some(path =>
    !normalizeProjectPath(path) || (path === '.' && effect !== 'folder'))) return deny('invalid_path');
  const all = (values, files, dirs) => values.every(value => covers(files, dirs, normalizeProjectPath(value)));
  const reads = effect === 'folder' || effect === 'read' || effect === 'git-read' || effect === 'edit';
  if ((reads && !all(paths, effect === 'folder' ? [] : scope.read, scope.readDirs)) ||
      !all(items.map(item => item.from), scope.read, scope.readDirs) ||
      (writes.has(effect) && !all([...paths, ...items.flatMap(item => effect === 'move' ? [item.from, item.to] : [item.to])], scope.write, scope.writeDirs))) return deny('outside_scope');
  if (!writes.has(effect)) return { decision: 'allow', reason: 'permitted' };
  if (scope.access === 'simulate') return { decision: 'simulate', reason: 'simulation' };
  if (scope.access === 'confirm') return { decision: 'confirm', reason: 'confirmation_required' };
  if (!scope.automatic) return deny('autonomy_opt_in');
  if (destructive.has(effect) || items.some(item => item.overwrite) || scope.suspicious) return deny('manual_review_required');
  return { decision: 'allow', reason: 'permitted' };
}
