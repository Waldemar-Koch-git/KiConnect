import { state } from '../core/state.js';
import { agentSessionHeader, onSessionLock } from '../auth/accounts.js';
import { tf } from '../core/i18n.js';
import { identifyChatgptMessage } from './chatgpt-strings.js';
import { toast } from '../ui/misc-ui.js';
import { escHtml } from '../core/html-utils.js';

export function chatgptErrorMarkup(message, wrapper, param, prefix = '') {
  const info = identifyChatgptMessage(message);
  if (!info) return null;
  const metadata = { ...info, wrapper, param, prefix };
  const label = prefix + tf(wrapper, { [param]: tf(info.key, info.vars) });
  return `<span data-chatgpt-error="${escHtml(JSON.stringify(metadata))}">${escHtml(label)}</span>`;
}

export function createChatgptError(message) {
  const error = new Error(translatedChatgptMessage(message));
  const info = identifyChatgptMessage(message);
  if (info) error.i18n = info;
  return error;
}

export function chatgptToast(message) {
  toast(translatedChatgptMessage(message));
  const element = document.getElementById('toast');
  if (element) setChatgptMessage(element, message);
}

export async function providerResponseError(provider, response, limit = 400) {
  const body = await response.text();
  if ([400, 422].includes(response.status) &&
      /reasoning_effort|reasoning\.effort|\bthinking\b/i.test(body) &&
      /unsupported|not supported|not permitted|unknown parameter|invalid value|not allowed|does not support/i.test(body)) {
    return new Error(tf('thinking.rejected') + '\n' + response.status + ': ' + (limit ? body.slice(0, limit) : body));
  }
  if (provider?.type === 'chatgpt') {
    let message = body;
    try { message = JSON.parse(body).error || body; } catch { /* Keep the original error. */ }
    return createChatgptError(message);
  }
  return new Error(`${response.status}: ${limit ? body.slice(0, limit) : body}`);
}

export function translatedChatgptMessage(message) {
  const info = identifyChatgptMessage(message);
  return info ? tf(info.key, info.vars) : String(message?.message || message || '');
}

export function setChatgptMessage(element, message) {
  const info = identifyChatgptMessage(message);
  if (info) {
    element.dataset.i18n = info.key;
    element.dataset.i18nVars = JSON.stringify(info.vars);
  } else {
    delete element.dataset.i18n;
    delete element.dataset.i18nVars;
  }
  element.textContent = translatedChatgptMessage(message);
}

const approvedPdfs = new Map();
onSessionLock(() => approvedPdfs.clear());

export function clearProviderPdfConsent(id) {
  approvedPdfs.delete(`${state._activeAccountId}:${id}`);
}

// A history entry can contain only a file chip after an edit or upload.
// Normalize the outgoing copy only. Tool calls can legitimately have null content.
function kimiMessages(messages) {
  const lastUser = messages.findLastIndex(m => m.role === 'user');
  return messages.flatMap((message, index) => {
    if (message.role !== 'user') return [message];
    let content = message.content;
    if (Array.isArray(content)) {
      const parts = content.filter(part => {
        if (!part) return false;
        if (part.type === 'text') return !!part.text?.trim();
        if (part.type === 'image_url') return !!part.image_url?.url?.trim();
        return true;
      });
      content = parts.every(p => p.type === 'text')
        ? parts.map(p => p.text).join('\n\n') : parts;
    }
    if (Array.isArray(content) || (typeof content === 'string' && content.trim())) {
      return [{ ...message, content }];
    }
    // Never submit an earlier prompt in place of the current one.
    if (index === lastUser) throw new Error(tf('js.emptyUserMessage'));
    return [];
  });
}

export async function providerRequestBody(provider, body, { askForPdf = true } = {}) {
  if (provider.type !== 'chatgpt') {
    const kimi = provider.type === 'kimi' || /^(?:moonshotai\/)?kimi-k3(?:[.-]|$)/i.test(body.model);
    if (kimi && Array.isArray(body.messages)) return JSON.stringify({ ...body, messages: kimiMessages(body.messages) });
    return JSON.stringify(body);
  }
  const accountId = state._activeAccountId;
  const sessionToken = state._agentSessionToken;
  const scope = `${accountId}:${provider.id}`;
  const approvals = approvedPdfs.get(scope) || new Set();
  approvedPdfs.set(scope, approvals);
  const files = [];
  for (const message of body.messages || []) {
    for (const part of Array.isArray(message.content) ? message.content : []) {
      if (part.type === 'file') {
        const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(part.file.file_data));
        const hash = Array.from(new Uint8Array(digest), b => b.toString(16).padStart(2, '0')).join('');
        files.push({ part, hash, name: part.file.filename });
      }
    }
  }
  if (files.length) {
    if (!sessionToken || state._agentSessionToken !== sessionToken || state._activeAccountId !== accountId) {
      throw createChatgptError('chatgpt.unlock');
    }
    if (approvedPdfs.get(scope) !== approvals) throw createChatgptError('chatgpt.notConnected');
  }
  const unapproved = files.filter(file => !approvals.has(file.hash));
  if (unapproved.length && askForPdf) {
    const names = [...new Set(unapproved.map(file => file.name))].join('\n');
    const approved = confirm(tf('chatgpt.pdfConsent', { names }));
    if (approved) unapproved.forEach(file => approvals.add(file.hash));
  }
  const output = structuredClone(body);
  for (const message of output.messages || []) {
    if (!Array.isArray(message.content)) continue;
    for (let index = 0; index < message.content.length; index++) {
      const part = message.content[index];
      if (part.type !== 'file') continue;
      const original = files.find(file => file.part.file.file_data === part.file.file_data && file.name === part.file.filename);
      if (!original || !approvals.has(original.hash)) message.content[index] = { type: 'text', text: tf('chatgpt.pdfDenied', { name: part.file.filename }) };
    }
  }
  output.chatgpt_pdf_consent = true; // Only approved PDFs survive the filter above.
  return JSON.stringify(output);
}

export function providerReady(provider) {
  if (provider?.type === 'openai-compat' && !provider.apiKey) {
    try {
      const url = new URL(provider.serverUrl);
      return ['http:', 'https:'].includes(url.protocol) && ['localhost', '127.0.0.1'].includes(url.hostname);
    } catch { return false; }
  }
  return !!provider && (provider.type === 'chatgpt' ? !!provider.chatgptConnected : !!provider.apiKey);
}

export function providerAuthHeaders(provider) {
  if (provider.type === 'openai-compat' && !provider.apiKey) return {};
  return provider.type === 'chatgpt' ? agentSessionHeader() : { Authorization: `Bearer ${provider.apiKey}` };
}

export async function chatgptRequest(id, action, method = 'GET', attempt = null) {
  if (!state._agentSessionToken) throw createChatgptError('chatgpt.unlock');
  const response = await fetch(`/chatgpt/${encodeURIComponent(id)}/${action}`, {
    method, headers: { ...agentSessionHeader(), 'X-KiConnect-Language': state.currentLang,
      ...(attempt ? { 'X-KiConnect-Attempt': attempt } : {}) }, cache: 'no-store',
    signal: AbortSignal.timeout(20000),
  });
  if (response.status === 404) throw createChatgptError('chatgpt.restartProxy');
  let data;
  try { data = await response.json(); }
  catch { throw createChatgptError('chatgpt.invalidProxy'); }
  if (!response.ok) throw createChatgptError(data.error || 'chatgpt.connectionFailed');
  return data;
}
