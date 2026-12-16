// Older chats stored a leading <thinking> block in the answer. Keep it
// readable without interpreting arbitrary HTML inside the reasoning text.
export function splitThinking(content) {
  const match = typeof content === 'string' &&
    /^\s*<(thinking|think)>\r?\n?([\s\S]*?)<\/\1>(?:\r?\n){0,2}/i.exec(content);
  if (!match) return { content };
  return { content: content.slice(match[0].length), _thinking: match[2].replace(/\r?\n$/, '') };
}

export function responseThinking(message) {
  const direct = message?.reasoning_content || message?.reasoning;
  if (typeof direct === 'string' && direct.trim()) return direct;
  const parts = Array.isArray(message?.content) ? message.content.filter(p => p?.type === 'thinking') : [];
  const chunks = parts.length ? parts : message?.reasoning_details;
  if (!Array.isArray(chunks)) return '';
  return chunks.map(p => Array.isArray(p?.thinking)
    ? p.thinking.map(t => t?.text || '').join('')
    : p?.thinking || p?.text || '').filter(t => typeof t === 'string').join('\n');
}

// Expansion belongs to this run or answer variant, never to the chat as a
// whole. Keep it in memory only, so a fresh session starts collapsed.
const views = new WeakMap();
export function transferThinkingView(from, to) {
  if (views.has(from) && to) views.set(to, views.get(from));
}

export function renderThinkingBlock(bubble, owner, text, translate) {
  if (!text || !owner) return;
  let block = bubble.querySelector(':scope > details.thinking-block');
  if (!block) {
    const view = views.get(owner) || { open: false };
    views.set(owner, view);
    block = document.createElement('details');
    block.className = 'thinking-block';
    block.open = view.open;
    block.ontoggle = () => { view.open = block.open; };
    block.append(document.createElement('summary'), document.createElement('pre'));
    bubble.prepend(block);
  }
  const pre = block.lastElementChild;
  if (pre.textContent !== text) {
    block.firstElementChild.textContent = translate('js.thinkingBlock', { n: text.length });
    pre.textContent = text;
  }
}
