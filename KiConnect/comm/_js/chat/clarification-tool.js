import definition from './clarification-tool.json' with { type: 'json' };

export const clarificationName = definition.name;
export const openAIClarificationTool = { type: 'function', function: definition };
export const anthropicClarificationTool = { name: definition.name, description: definition.description, input_schema: definition.parameters };
export const maxQuestions = definition.parameters.properties.questions.maxItems;
export const maxQuestionPayload = 48000;

export function clarificationQuestions(calls = []) {
  return calls.flatMap(call => {
    if (call.name !== clarificationName) return [];
    let args = call.arguments;
    if (typeof args === 'string') {
      if (args.length > maxQuestionPayload) return [];
      try { args = JSON.parse(args); } catch { return []; }
    }
    if (!args || !Array.isArray(args.questions) || !args.questions.length || args.questions.length > maxQuestions ||
        Object.keys(args).some(key => key !== 'questions')) return [];
    const valid = args.questions.every(item => typeof item?.question === 'string' && item.question.trim() &&
      Object.keys(item).every(key => key === 'question' || key === 'options') &&
      (!Object.hasOwn(item, 'options') || (Array.isArray(item.options) && item.options.length <= 6 &&
        item.options.every(option => typeof option === 'string' && option.trim()))));
    return valid ? args.questions : [];
  });
}

export function clarificationStream() {
  const calls = new Map();
  return {
    openAI(deltas) {
      if (!Array.isArray(deltas)) return;
      deltas.forEach((delta, position) => {
        const { index, function: fn } = delta || {};
        if (!fn) return;
        const key = index ?? position;
        const call = calls.get(key) || { name: '', arguments: '' };
        if (typeof fn.name === 'string') call.name = fn.name.startsWith(call.name) ? fn.name : call.name + fn.name;
        if (typeof fn.arguments === 'string' && call.arguments.length <= maxQuestionPayload) call.arguments += fn.arguments;
        calls.set(key, call);
      });
    },
    anthropic(event) {
      const block = event.content_block;
      if (event.type === 'content_block_start' && block?.type === 'tool_use' && block.name === clarificationName) {
        calls.set(event.index, { name: block.name, input: block.input, arguments: '' });
      } else if (event.type === 'content_block_delta' && event.delta?.type === 'input_json_delta') {
        const call = calls.get(event.index);
        if (call && typeof event.delta.partial_json === 'string' && call.arguments.length <= maxQuestionPayload) {
          call.arguments += event.delta.partial_json;
        }
      }
    },
    questions() {
      return clarificationQuestions([...calls.values()].map(call => ({ ...call, arguments: call.arguments || call.input })));
    },
  };
}

export function nativeToolsRejected(status, reason) {
  return [400, 422, 501].includes(status) && /\b(?:tools?|tool_choice|function calling|chat template)\b/i.test(reason) &&
    /unsupported|not supported|does not support|unknown|unexpected|not allowed|not enabled|not implemented|requires?/i.test(reason);
}
