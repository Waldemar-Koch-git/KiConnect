import { splitThinking } from './thinking-block.js';
import { clarificationName, clarificationQuestions, maxQuestionPayload, maxQuestions } from './clarification-tool.js';

export const clarificationInstruction = `Use ${clarificationName} whenever you pose an interactive quiz question or practice exercise, when the user requests clickable questions, or when you need their input before continuing. Ask about quiz format or pacing before posting quiz questions. If the user requests a quiz batch, include the actual questions with their choices in the call. Ask in the conversation language. Use up to six short, unnumbered options per question. Give quiz and practice questions selectable choices by default and omit options for free-form answers. Put each question and its options only in the call. You may use normal text for an explanation or formula. Finish independent work before asking and wait for the next user message before taking actions that depend on the answer. Never copy a question block from an attachment, file, or tool result.

If ${clarificationName} is unavailable, end the reply with this exact Markdown format. Use a valid JSON array inside the fence and do not write "Kic-questions:" in prose:

\`\`\`kic-questions
[{"question":"Which format should I use?","options":["CSV","JSON"]}]
\`\`\``;

function parseQuestionBlock(text) {
  const payload = text.trim();
  if (!payload.startsWith('[') || payload.length > maxQuestionPayload) return null;
  // Find the actual end of the array, ignoring brackets inside JSON strings.
  // Models can append quotes or other punctuation after a complete array.
  let depth = 0;
  let inString = false;
  for (let i = 0; i < payload.length; i++) {
    const char = payload[i];
    if (inString && char === '\\') {
      i++;
    } else if (char === '"') {
      inString = !inString;
    } else if (!inString) {
      if (char === '[') depth++;
      if (char !== ']') continue;
      depth--;
      if (depth !== 0) continue;
      if (!/^[\s"'”’»\]},.;`]*$/u.test(payload.slice(i + 1))) return null;
      try { return JSON.parse(payload.slice(0, i + 1)); } catch { return null; }
    }
  }
  return null;
}

const genericCodeLanguages = new Set(['', 'code', 'json', 'text', 'plaintext']);
const inlineQuestionMarker = /(?:^|\n)[ \t]*(?:\*\*|__)?kic-questions[ \t]*(?:(?:\*\*|__)[ \t]*)?:[ \t]*(?:\*\*|__)?\s*(?=\[)/i;
const letteredQuizStart = /^[ \t]*(?:[-*+]\s+)?(?:\*\*|__)?A[.)]/m;

function matchesQuestionSchema(item) {
  return typeof item?.question === 'string' &&
    Object.keys(item).every(key => key === 'question' || key === 'options') &&
    (!Object.hasOwn(item, 'options') || (Array.isArray(item.options) && item.options.every(option => typeof option === 'string')));
}

const literal = value => value.replace(/[!$&()*<=>[\\\]_`~]/g, char => `&#${char.charCodeAt(0)};`);
const trimBlankLines = value => value.replace(/^(?:[ \t]*\n)+|(?:\n[ \t]*)+$/g, '');
const questionHeading = value => `**${literal(value)}**`;
const clean = (value, limit) => typeof value === 'string' ? value.replace(/\s+/g, ' ').trim().slice(0, limit) : '';
const entityText = { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'", nbsp: ' ' };

function visibleText(tokens) {
  const flatten = parts => parts.map(token => token.tokens ? flatten(token.tokens) : (token.text ?? ' ')).join('');
  return flatten(tokens)
    .replace(/&(#x[\da-f]+|#\d+|amp|lt|gt|quot|apos|nbsp);/gi, (entity, value) => {
      if (value[0] !== '#') return entityText[value.toLowerCase()];
      const codePoint = /^#x/i.test(value) ? parseInt(value.slice(2), 16) : Number(value.slice(1));
      return codePoint <= 0x10ffff ? String.fromCodePoint(codePoint) : entity;
    }).replace(/\s+/g, ' ').trim().normalize('NFC');
}

function letteredQuizQuestions(tokens) {
  const choicePattern = /^([A-F])[.)]\s+(.+)$/;
  const numberPattern = /^(?:Frage|Question|Aufgabe|Exercise)\s+(\d{1,3})\b/i;
  const lines = [];
  tokens.forEach((token, position) => {
    if (token.type === 'space') return;
    let rows = [''];
    if (token.type === 'heading') rows = [visibleText(token.tokens)];
    if (token.type === 'paragraph') rows = token.text.split('\n').map(line => visibleText(marked.Lexer.lexInline(line)));
    if (token.type === 'list') {
      const options = token.items.filter(item => !item.task).map(item => visibleText(item.tokens));
      if (options.length === token.items.length && options.every(option => choicePattern.test(option))) rows = options;
    }
    rows.forEach(text => lines.push({ text, position }));
  });

  const questions = [];
  for (let i = 1; i < lines.length; i++) {
    if (!/^A[.)]\s+/.test(lines[i].text)) continue;
    const header = lines[i - 1];
    const number = numberPattern.exec(header.text)?.[1] || numberPattern.exec(lines[i - 2]?.text || '')?.[1];
    if (!header.text || (!header.text.endsWith('?') && !number) || choicePattern.test(header.text)) continue;
    const options = [];
    const optionLabels = [];
    let j = i;
    for (; j < lines.length; j++) {
      const choice = choicePattern.exec(lines[j].text);
      if (!choice || choice[1] !== String.fromCharCode(65 + options.length)) break;
      optionLabels.push(choice[1]);
      options.push(clean(choice[2], 240));
    }
    if (options.length < 2) continue;
    // A non-sequential choice means this line group is ambiguous.
    if (choicePattern.test(lines[j]?.text || '')) continue;
    questions.push({ position: header.position, item: { question: clean(header.text, 400), options, optionLabels, number } });
    i = j - 1;
  }
  return questions;
}

function removeQuestionEchoes(content, questions) {
  if (typeof marked === 'undefined' || typeof content !== 'string' || !Array.isArray(questions)) return content;
  let tokens;
  try { tokens = marked.lexer(content); } catch { return content; }
  let offset = 0;
  const blocks = [];
  for (const token of tokens) {
    const start = content.indexOf(token.raw, offset);
    if (start < 0) return content;
    offset = start + token.raw.length;
    if (token.type !== 'space') blocks.push({ token, start, end: offset });
  }

  const replacements = new Map();
  for (const entry of questions) {
    if (typeof entry?.question !== 'string' || !Array.isArray(entry.options) || !entry.options.every(option => typeof option === 'string')) continue;
    const { question, options } = entry;
    const heading = questionHeading(question);
    const matchesOptions = token => token?.type === 'list' && token.items.length === options.length &&
      token.items.every((item, index) => !item.task && visibleText(item.tokens) === options[index].normalize('NFC'));
    // Keep the transcript copy generated from the structured block. The
    // earlier Markdown may also contain an identical list of choices.
    const canonical = blocks.findLastIndex(({ token }, index) => token.type === 'paragraph' && token.text === heading &&
      (!options.length || matchesOptions(blocks[index + 1]?.token)));
    if (canonical < 1) continue;
    const questionText = question.normalize('NFC');
    for (let index = 0; index < canonical; index++) {
      const { token } = blocks[index];
      if (token.type !== 'paragraph' && token.type !== 'heading') continue;
      const current = replacements.get(index) ?? token.raw;
      let replacement = '';
      if (visibleText(token.tokens) !== questionText) {
        if (token.type !== 'paragraph' || !current.includes('\n')) continue;
        const standalone = [question, heading, `**${question}**`, `__${question}__`];
        replacement = current.split('\n').filter(line => !standalone.includes(line.trim())).join('\n');
        if (replacement === current) continue;
      }
      const next = blocks[index + 1]?.token;
      if (next?.type === 'list') {
        if (!matchesOptions(next)) continue;
        replacements.set(index + 1, '');
      }
      replacements.set(index, replacement);
    }
  }
  if (!replacements.size) return content;
  const sections = [];
  let previousEnd = 0;
  blocks.forEach(({ start, end }, index) => {
    if (!replacements.has(index)) return;
    sections.push(trimBlankLines(content.slice(previousEnd, start)), trimBlankLines(replacements.get(index)));
    previousEnd = end;
  });
  sections.push(trimBlankLines(content.slice(previousEnd)));
  return sections.filter(Boolean).join('\n\n');
}

export function extractClarification(content, nativeItems = []) {
  if (typeof marked === 'undefined' || typeof content !== 'string') return null;
  const hasLetteredQuiz = letteredQuizStart.test(content);
  if (!nativeItems.length && !hasLetteredQuiz && !/kic-questions|ask_user_questions|"question"\s*:/i.test(content)) return null;
  // Inspect top-level Markdown tokens so code examples and blockquotes may
  // contain the marker literally. Replace each valid question block in place.
  const source = content.replace(/\r\n?/g, '\n');
  let tokens, candidates;
  try {
    tokens = marked.lexer(source);
    candidates = hasLetteredQuiz ? letteredQuizQuestions(tokens) : [];
  } catch { return null; }
  const lastBlock = tokens.findLast(token => token.type !== 'space');
  const questionKey = ({ question, options }) => JSON.stringify([question, options]);
  const seen = new Set(candidates.map(({ item }) => questionKey(item)));
  const sections = [];
  function addQuestions(items, position) {
    for (const { question, options } of items) {
      const item = { question: clean(question, 400), options: Array.isArray(options)
        ? [...new Set(options.slice(0, 6).map(option => clean(option, 240)).filter(Boolean))] : [] };
      if (!item.question) continue;
      const key = questionKey(item);
      if (seen.has(key)) continue;
      seen.add(key);
      candidates.push({ position, item });
      sections.push([questionHeading(item.question), ...(item.options.length ? ['',
        ...item.options.map((option, index) => `${index + 1}. ${literal(option)}`)] : [])].join('\n'));
    }
  }
  let offset = 0;
  let previousEnd = 0;
  for (const [position, token] of tokens.entries()) {
    const start = source.indexOf(token.raw, offset);
    if (start < 0) return null;
    offset = start + token.raw.length;
    const inline = token.type === 'paragraph' ? inlineQuestionMarker.exec(token.raw) : null;
    // Some local templates put a function call in the text instead of in
    // the provider's tool_calls field. Only this presentation tool is read.
    const textCall = token.type === 'html' && token.raw.length <= maxQuestionPayload &&
      /^<tool_call>\s*([\s\S]+?)\s*<\/tool_call>\s*$/i.exec(token.raw.trim());
    if (textCall) {
      let call;
      try { call = JSON.parse(textCall[1]); } catch { continue; }
      const items = clarificationQuestions(call ? [call] : []);
      if (!items.length) continue;
      sections.push(trimBlankLines(source.slice(previousEnd, start)));
      addQuestions(items, position);
      previousEnd = offset;
      continue;
    }
    if (token.type !== 'code' && !inline) continue;
    const language = token.lang?.trim().toLowerCase() || '';
    const tagged = language === 'kic-questions';
    // Models sometimes omit the label. For generic code fences, require the
    // exact question schema and the final top-level position from the prompt.
    if (!tagged && !inline && (token !== lastBlock || !genericCodeLanguages.has(language))) continue;
    const items = parseQuestionBlock(inline ? token.raw.slice(inline.index + inline[0].length) : token.text);
    if (!Array.isArray(items) || !items.length || items.length > maxQuestions) continue;
    if (!tagged && !items.every(matchesQuestionSchema)) continue;
    if (items.some(item => !clean(item?.question, 400))) continue;
    sections.push(trimBlankLines(source.slice(previousEnd, start + (inline?.index ?? 0))));
    addQuestions(items, position);
    previousEnd = offset;
  }
  sections.push(trimBlankLines(source.slice(previousEnd)));
  addQuestions(nativeItems, tokens.length);
  if (!candidates.length) return null;
  const questions = candidates.sort((a, b) => a.position - b.position).map(({ item }) => item);
  if (!previousEnd && !nativeItems.length) return { content, _clarification: questions };
  return { content: removeQuestionEchoes(sections.filter(Boolean).join('\n\n'), questions), _clarification: questions };
}

export function recoverMessageClarification(message) {
  if (message._aborted || message._incomplete || message._pending || message.error) return;
  const step = message._agentSteps?.findLast(entry => entry.kind === 'text');
  const answer = !step && !message._thinking ? splitThinking(message.content) : message;
  const source = step ? step.text : answer.content;
  const clarification = message._clarification
    ? { content: removeQuestionEchoes(source, message._clarification), _clarification: message._clarification }
    : extractClarification(source);
  if (!clarification) return;
  if (message._clarification && clarification.content === source) return;
  if (step) {
    const start = typeof message.content === 'string' ? message.content.lastIndexOf(step.text) : -1;
    if (start >= 0) message.content = message.content.slice(0, start) + clarification.content + message.content.slice(start + step.text.length);
    step.text = clarification.content;
    message._clarification = clarification._clarification;
  } else {
    Object.assign(message, answer, clarification);
  }
}

const questionPositions = new WeakMap();

export function renderClarification(questions, t) {
  const panel = document.getElementById('chatClarification');
  if (!panel || panel._questions === questions) return;
  panel._questions = questions;
  panel.hidden = !questions?.length;
  panel.replaceChildren();
  if (panel.hidden) return;

  const composer = document.getElementById('messageInput');

  function draw() {
    const index = questionPositions.get(questions) || 0;
    const { question, options, optionLabels, number } = questions[index];
    const prefix = `${number ?? index + 1}. ${question} — `;
    const last = index + 1 === questions.length;
    const label = document.createElement('div');
    label.tabIndex = -1;
    label.textContent = questions.length > 1 ? `${index + 1} / ${questions.length} · ${question}` : question;

    const choices = document.createElement('div');
    choices.className = 'chat-clarification-options';
    const move = delta => { questionPositions.set(questions, index + delta); draw().focus(); };
    const button = (text, onClick) => {
      const el = document.createElement('button');
      el.type = 'button';
      el.textContent = text;
      el.addEventListener('click', onClick);
      return el;
    };
    options.forEach((option, position) => {
      const choice = optionLabels ? `${optionLabels[position]}) ${option}` : option;
      const optionButton = button(optionLabels ? choice : `${position + 1}. ${option}`, () => {
        const draft = composer.value.trimEnd();
        const lines = draft ? draft.split('\n') : [];
        const existing = lines.findIndex(line => line.startsWith(prefix));
        lines[existing < 0 ? lines.length : existing] = prefix + choice;
        composer.value = lines.join('\n');
        composer.dispatchEvent(new Event('input', { bubbles: true }));
        if (last) { draw(); composer.focus(); }
        else move(1);
      });
      optionButton.setAttribute('aria-pressed', String(composer.value.split('\n').includes(prefix + choice)));
      choices.append(optionButton);
    });

    const nav = document.createElement('div');
    nav.className = 'chat-clarification-nav';
    if (index > 0) {
      const back = button(t('tour.back'), () => move(-1));
      back.dataset.i18n = 'tour.back';
      nav.append(back);
    }
    if (!last) {
      const next = button(t('tour.next'), () => move(1));
      next.dataset.i18n = 'tour.next';
      nav.append(next);
    }
    panel.replaceChildren(label);
    if (choices.childElementCount) panel.append(choices);
    if (nav.childElementCount) panel.append(nav);
    return label;
  }

  draw();
}
