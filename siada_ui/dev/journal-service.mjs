export function validateJournalRequest(request) {
  if (!request || typeof request !== 'object' || Array.isArray(request)
    || typeof request.entryId !== 'string' || !request.entryId.trim() || request.entryId.length > 160
    || !Array.isArray(request.messages) || !request.messages.length || request.messages.length > 60
    || request.messages[0]?.role !== 'user' || typeof request.finish !== 'boolean') throw new Error('Invalid journal request.');
  let total = 0;
  for (const message of request.messages) {
    if (!message || !['user', 'assistant'].includes(message.role)
      || typeof message.text !== 'string' || !message.text.trim() || message.text.length > (message === request.messages[0] ? 100000 : 10000)) throw new Error('Invalid journal message.');
    total += message.text.length;
  }
  if (total > 100000) throw new Error('Journal conversation is too long.');
  return request;
}

function simulation(request) {
  const facts = request.messages.filter((message) => message.role === 'user').map((message) => message.text);
  const asked = request.messages.filter((message) => message.role === 'assistant').map((message) => message.text);
  let summary = null;
  if (asked.length) {
    const sentences = [...new Set(facts.flatMap((fact) => fact.split(/(?<=[。！？\n])/u)).map((sentence) => sentence.trim()).filter(Boolean))];
    const body = sentences.slice(0, 5).join(' ').slice(0, 1200);
    summary = body;
  }
  return { needsQuestion: false, question: null, summary, mode: 'simulation' };
}

export function validateJournalDecision(decision, request) {
  if (!decision || typeof decision.needsQuestion !== 'boolean') throw new Error('Invalid model decision.');
  const hadQuestions = request.messages.some((message) => message.role === 'assistant');
  if (request.finish && decision.needsQuestion) throw new Error('A finished note cannot ask another question.');
  for (const name of ['question', 'summary']) {
    const required = name === 'question' ? decision.needsQuestion : hadQuestions || decision.needsQuestion;
    if (!required) {
      if (decision[name] !== null) throw new Error(`Unexpected ${name}.`);
      continue;
    }
    if (typeof decision[name] !== 'string' || !decision[name].trim()) throw new Error(`Invalid ${name}.`);
  }
  if (decision.needsQuestion && (decision.question.length > 300
    || request.messages.some((message) => message.role === 'assistant' && message.text === decision.question))) throw new Error('Invalid or repeated model question.');
  if (decision.summary && decision.summary.length > 1200) throw new Error('Model summary is too long.');
  return decision;
}

export function createJournalProcessor() {
  return async (input) => {
    const request = validateJournalRequest(input);
    return validateJournalDecision(simulation(request), request);
  };
}