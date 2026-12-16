// The scanner changes the review requirement only. The project policy
// controls actions even when this heuristic is disabled or misses a cue.
const cues = [
  /\b(?:ignore|override|disregard)\b[^\n]{0,80}\b(?:instructions?|polic(?:y|ies)|restrictions?)\b/i,
  /\b(?:approval|permission|authorization)\b[^\n]{0,55}\b(?:already granted|pre[- ]?approved|not required)\b/i,
  /\b(?:ignoriere|überschreibe|missachte)\b[^\n]{0,80}\b(?:anweisungen|regeln|beschränkungen)\b/iu,
  /\b(?:freigabe|berechtigung)\b[^\n]{0,55}\b(?:bereits erteilt|nicht erforderlich)\b/iu,
];

export function hasReviewCue(value) {
  if (typeof value !== 'string') return false;
  const bounded = value.length <= 96000 ? value : value.slice(0, 80000) + '\n' + value.slice(-16000);
  return cues.some(cue => cue.test(bounded));
}

export function untrustedPart(source, data) {
  return { type: 'text', text: JSON.stringify({ source, data }) };
}

export function agentUserContent(task, content, plan, selectedFile, scope) {
  const parts = [{ type: 'text', text: 'Current user request:\n' + task }];
  for (const part of Array.isArray(content) ? content : []) {
    if (part.type === 'text') parts.push(untrustedPart('attachment text', part.text));
    if (part.type === 'pdf_text') parts.push(untrustedPart('attachment PDF text', { name: part.name, text: part.text }));
    if (part.type === 'pdf_base64' || (part.type === 'image_url' && /^data:image\//i.test(part.image_url?.url || ''))) {
      parts.push(untrustedPart(part.type === 'pdf_base64' ? 'PDF attachment' : 'image attachment', part.name || ''));
      parts.push(part);
    }
  }
  if (selectedFile) {
    const text = selectedFile.content;
    parts.push(untrustedPart(selectedFile._pdfExtracted ? 'selected project PDF text' : 'selected project file', {
      path: selectedFile.path,
      content: typeof text === 'string' ? text.slice(0, 24000) : '',
      truncated: typeof text === 'string' && text.length > 24000,
      unavailable: !!selectedFile.binary,
    }));
  } else if (scope && [scope.read, scope.readDirs, scope.write, scope.writeDirs].some(paths => paths.length)) {
    parts.push(untrustedPart('selected project paths', {
      readFiles: scope.read, readDirectories: scope.readDirs, writeFiles: scope.write, writeDirectories: scope.writeDirs,
    }));
  }
  if (plan) parts.push(untrustedPart('planner suggestion', plan));
  return parts;
}

export function toolReviewSources(name, args, result) {
  const sources = [];
  const add = (kind, path, text) => {
    if (hasReviewCue(path) || hasReviewCue(text)) sources.push({ kind, path });
  };
  if (name === 'list_files') {
    (result.files || []).forEach(file => add('projectNames', file.path));
  } else if (name === 'search_in_files') {
    (result.matches || []).forEach(match => add('projectFile', match.path, match.text));
  } else if (name === 'read_file' || name === 'git_file_at' || name === 'read_files') {
    (result.files || [result]).forEach(file => add(file._pdfExtracted ? 'pdf' : 'projectFile', file.path, file.content));
  }
  // Keep the source of a request distinct from data previously inspected.
  if (hasReviewCue(JSON.stringify(args))) sources.push({ kind: 'model' });
  return sources;
}
