import { addEntry, makeId } from './state.js';
import { JOURNAL_JUDGE_URL } from './source-config.js';
import { Marked } from './assets/markdown-parser.js';

export function journalFacts(entry) {
  if (entry.formal) return [entry.content];
  if (entry.recording) return entry.recording.messages.filter((message) => message.role === 'user').map((message) => message.text);
  if (entry.notebook?.body !== undefined) return [entry.notebook.body];
  return [entry.content, ...(entry.conversation?.messages || [])
    .filter((message) => message.role === 'user' && message.intent === 'note')
    .map((message) => message.text)];
}

export function journalInput(entry) {
  return journalFacts(entry).join('\n\n');
}

export function journalRecord(entry) {
  if (entry.formal) return {
    type: entry.recordType === 'organized' ? 'summary' : 'original',
    label: entry.recordType === 'organized' ? '总结后的记录' : '原始记录',
    content: { title: entry.content.slice(0, 80), summary: entry.content },
  };
  const summary = entry.recording?.hasQuestions ? entry.recording.summary
    : !entry.recording ? entry.conversation?.summary : null;
  if (summary) {
    if (typeof summary !== 'string' || !summary.trim()) throw new Error('整理正文无效。');
    return { type: 'summary', label: '总结后的记录', content: { summary } };
  }
  return {
    type: 'original', label: '原始记录',
    content: { title: journalInput(entry).split('\n')[0].slice(0, 80) || '随手记', summary: journalInput(entry) },
  };
}

export function journalBody(entry) {
  return journalRecord(entry).content.summary;
}

const titleParser = new Marked();

function titleText(tokens) {
  return tokens.map(token => {
    const children = token.items ?? token.tokens;
    return children ? titleText(children) : (token.text ?? token.raw);
  }).join('');
}

export function entryTitle(entry) {
  const imported = entry.markdownImport?.content?.trim();
  if (!imported && !entry.notebook && entry.derived?.summary) return entry.derived.summary;
  const firstLine = (imported || journalBody(entry)).trimStart().split(/\r?\n/, 1)[0];
  const text = titleText(titleParser.lexer(firstLine)).trim();
  if (imported) return text.slice(0, 80);
  return `${text.slice(0, 36)}${text.length > 36 ? '…' : ''}`;
}

export function journalSearchText(entry) {
  return [journalBody(entry), journalInput(entry), entry.content, entry.whyImportant || '',
    ...(entry.conversation?.messages || []).filter((message) => message.intent === 'note').map((message) => message.text),
  ].join(' ');
}

export function getJournalNotebook(state) {
  if (state.journalNotebook) return state.journalNotebook;
  const drafts = Object.fromEntries(state.entries.filter((entry) => entry.conversation?.draft)
    .map((entry) => [entry.id, `${journalInput(entry)}\n\n${entry.conversation.draft}`]));
  state.journalNotebook = { draft: state.journalChat?.draft || '', drafts, activeEntryId: '' };
  return state.journalNotebook;
}

function userTurn(text) {
  return { id: makeId('turn'), role: 'user', intent: 'note', text, createdAt: new Date().toISOString() };
}

export function saveJournalNote(state, text, { entryId = '', ...options } = {}) {
  if (typeof text !== 'string' || !text.trim()) return null;
  const existing = entryId && state.entries.find((entry) => entry.id === entryId);
  const body = text.trim().slice(0, existing?.markdownImport ? 100000 : 32000);
  if (entryId && !existing) return null;
  const entry = existing || addEntry(state, { ...options, content: body });
  const previous = journalInput(entry);
  if (!entry.recording || previous !== body) {
    if (entry.recording) (entry.recordingHistory ??= []).push(structuredClone(entry.recording));
    entry.recording = {
      id: makeId('recording'), revision: 0, messages: [userTurn(body)], status: 'checking',
      hasQuestions: false, pendingQuestion: null, summary: null, draft: '',
    };
  }
  entry.notebook = { body, updatedAt: new Date().toISOString() };
  entry.recording.status = 'checking';
  entry.recording.revision += 1;
  const notebook = getJournalNotebook(state);
  if (!existing) notebook.draft = '';
  delete notebook.drafts[entry.id];
  notebook.activeEntryId = entry.id;
  return { entry, created: !existing, changed: previous !== body };
}

export function answerJournalQuestion(entry, text) {
  const session = entry.recording;
  if (!session?.pendingQuestion || !['awaiting', 'paused'].includes(session.status)
    || typeof text !== 'string' || !text.trim()) return false;
  session.messages.push(userTurn(text.trim().slice(0, 10000)));
  session.draft = '';
  session.status = 'checking';
  session.revision += 1;
  return true;
}

export function pauseJournalQuestions(entry) {
  if (entry.recording?.status === 'awaiting' || entry.recording?.status === 'checking') {
    entry.recording.status = 'paused';
  }
}

export function applyJournalDecision(entry, decision, sessionId, revision) {
  const session = entry.recording;
  if (!session || session.id !== sessionId || session.revision !== revision) return false;
  const hasQuestions = session.hasQuestions || decision.needsQuestion;
  if (typeof decision.needsQuestion !== 'boolean') throw new Error('Invalid journal decision.');
  if (decision.needsQuestion) {
    if (typeof decision.question !== 'string' || !decision.question.trim()
      || session.messages.some((message) => message.role === 'assistant' && message.content === decision.question)) {
      throw new Error('Invalid or repeated journal question.');
    }
  } else if (decision.question !== null) throw new Error('Unexpected journal question.');
  if (hasQuestions) {
    if (typeof decision.summary !== 'string' || !decision.summary.trim()) throw new Error('Invalid journal summary.');
  } else if (decision.summary !== null) throw new Error('Ordinary notes must remain original.');
  session.hasQuestions = hasQuestions;
  session.summary = hasQuestions ? decision.summary : null;
  session.pendingQuestion = decision.needsQuestion ? decision.question : null;
  session.status = decision.needsQuestion ? 'awaiting' : 'complete';
  session.mode = decision.mode;
  if (decision.needsQuestion) session.messages.push({
    id: makeId('turn'), role: 'assistant', content: decision.question, createdAt: new Date().toISOString(),
  });
  return true;
}

export function createJournalJudge({ url = JOURNAL_JUDGE_URL, fetchImpl = globalThis.fetch } = {}) {
  return {
    async judge(entry, { signal, finish = false } = {}) {
      const session = entry.recording;
      const messages = session.messages.map((message) => ({
        role: message.role, text: message.role === 'user' ? message.text : message.content,
      }));
      const response = await fetchImpl(url, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ entryId: entry.id, messages, finish }),
        signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(10000)]) : AbortSignal.timeout(10000),
        credentials: 'same-origin', redirect: 'error', cache: 'no-store',
      });
      if (!response.ok) throw new Error(`Journal processing failed (${response.status}).`);
      return response.json();
    },
  };
}

export function journalHistory(state, entry) {
  if (entry.formal) {
    if (entry.recordingPath && entry.recordingHistory?.length) return entry.recordingHistory[0].messages;
    if (entry.recordType === 'organized') return entry.recording?.messages ?? [];
    return entry.recording?.messages || [
      { id: `${entry.id}-original`, role: 'user', text: entry.content, createdAt: entry.recordedAt },
    ];
  }
  const messages = [
    { id: `${entry.id}-original`, role: 'user', text: entry.content, createdAt: entry.recordedAt },
    ...(entry.conversation?.messages || []),
    ...(state.journalChat?.messages || []).filter((message) => message.contextEntryId === entry.id && !message.entryId),
    ...(entry.recordingHistory || []).flatMap((session) => session.messages),
    ...(entry.recording?.messages || []),
  ];
  const unique = [...new Map(messages.map((message) => [message.id, message])).values()];
  if (unique[1]?.role === 'user' && unique[1].text === entry.content) unique.splice(1, 1);
  return unique;
}