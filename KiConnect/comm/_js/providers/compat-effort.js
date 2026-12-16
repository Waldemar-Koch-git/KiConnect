// Server declarations are transient. User selections persist with the provider.
const catalogs = new Map();

function modelKey(provider, id) {
  return JSON.stringify([provider.type, provider.serverUrl, id]);
}

export function thinkingChoice(provider, id) {
  if (!provider || !id) return;
  return provider.thinkingChoices?.[modelKey(provider, id)];
}

export function setThinkingChoice(provider, id, mode) {
  provider.thinkingChoices ??= {};
  provider.thinkingChoices[modelKey(provider, id)] = mode;
}

export function hasObservedThinking(provider, id) {
  return !!provider?.observedThinking?.[modelKey(provider, id)];
}

export function reasoningText(message) {
  return [message?.reasoning_content, message?.reasoning].find(v => typeof v === 'string' && v.length) || '';
}

// Record only positive evidence, never the text or a claim that the effort was honored.
export function observeThinking(provider, id, message, usage) {
  if (!provider || !id || hasObservedThinking(provider, id)) return false;
  const content = message?.content;
  const evidence = reasoningText(message).trim() ||
    usage?.completion_tokens_details?.reasoning_tokens > 0 ||
    usage?.output_tokens_details?.reasoning_tokens > 0 || usage?.reasoning_tokens > 0 ||
    (Array.isArray(content) && content.some(p => p?.type === 'thinking' && p.thinking?.length)) ||
    (typeof content === 'string' && /^\s*<(think|thinking)>\s*\S[\s\S]*?<\/\1>/i.test(content));
  if (!evidence) return false;
  provider.observedThinking ??= {};
  provider.observedThinking[modelKey(provider, id)] = true;
  return true;
}

export function updateCompatEffort(provider, models) {
  if (provider.type !== 'openai-compat') return;
  const levels = new Set();
  for (const model of models) {
    const id = (model.id || model.name || '').replace(/^models\//, '');
    if (Array.isArray(model.supported_parameters) && model.supported_parameters.includes('reasoning_effort')) {
      levels.add(id);
    }
  }
  catalogs.set(provider.id, { url: provider.serverUrl, levels });
}

export function hasCompatEffort(provider, id) {
  if (provider?.type !== 'openai-compat') return false;
  const catalog = catalogs.get(provider.id);
  return !!(catalog && catalog.url === provider.serverUrl && catalog.levels.has(id));
}

