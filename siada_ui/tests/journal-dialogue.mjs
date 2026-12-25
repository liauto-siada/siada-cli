import test from 'node:test';
import assert from 'node:assert/strict';
import { addEntry, loadState, persistState } from '../public/state.js';
import {
  getJournalNotebook, saveJournalNote, answerJournalQuestion, pauseJournalQuestions, applyJournalDecision,
  createJournalJudge, journalInput, journalRecord, journalBody, journalHistory, journalSearchText, entryTitle,
} from '../public/journal-dialogue.js';
import { createInitialState, useStorage } from './fixtures.js';

test('Journal titles extract visible Markdown text before truncating without changing the body', () => {
  for (const [line, expected] of [
    ['## 1', '1'], ['# **工作**', '工作'], ['*测试*', '测试'], ['- 明天开会', '明天开会'],
    ['1. 需求评审', '需求评审'], ['#123', '#123'], ['`## 1`', '## 1'],
    ['**' + '字'.repeat(37) + '**', '字'.repeat(36) + '…'],
  ]) {
    const content = `${line}\n\n正文`;
    const entry = { formal: true, content };
    assert.equal(entryTitle(entry), expected);
    assert.equal(journalBody(entry), content);
  }
  const entry = { formal: true, content: '## 1', derived: { summary: '摘要' } };
  assert.equal(entryTitle(entry), '摘要');
  assert.equal(entryTitle({ ...entry, markdownImport: { content: '## *导入*' } }), '导入');
});

test('An organized record without source messages does not display its body as chat history', () => {
  const entry = { id: '1', formal: true, recordType: 'organized', content: '整理后正文' };
  assert.equal(journalBody(entry), '整理后正文');
  assert.deepEqual(journalHistory({}, entry), []);
});

async function judge(entry, finish = false) {
  const session = entry.recording;
  // Supply deterministic model outputs to test state transitions, not demo rules.
  const facts = session.messages.filter((message) => message.role === 'user').map((message) => message.text);
  const needsQuestion = !finish && entry.content === '今天有点受启发' && facts.length < 3;
  const decision = {
    needsQuestion,
    question: needsQuestion ? `question ${facts.length}` : null,
    summary: needsQuestion || session.hasQuestions ? facts.join(' ') : null,
  };
  assert.equal(applyJournalDecision(entry, decision, session.id, session.revision), true);
  return decision;
}

test('Invalid and stale decisions leave committed answers intact and cannot mutate newer sessions', async () => {
  const state = createInitialState();
  const entry = saveJournalNote(state, '今天有点受启发').entry;
  const decision = await judge(entry);
  answerJournalQuestion(entry, '和朋友聊天时想到的。');
  const session = structuredClone(entry.recording);
  assert.throws(() => applyJournalDecision(entry, { ...decision, summary: null }, session.id, session.revision));
  assert.deepEqual(entry.recording, session);
  assert.equal(applyJournalDecision(entry, decision, session.id, session.revision - 1), false);
  saveJournalNote(state, '另一段修改后的原话。', { entryId: entry.id });
  assert.equal(applyJournalDecision(entry, decision, session.id, session.revision), false);
  assert.equal(entry.recordingHistory[0].messages.at(-1).text, '和朋友聊天时想到的。');
  assert.equal(journalInput(entry), '另一段修改后的原话。');
});

test('Questions, answers, paused status and new-note and answer drafts survive reloads', async (t) => {
  useStorage(t);
  const seed = createInitialState();
  const state = loadState(seed);
  const entry = saveJournalNote(state, '今天有点受启发').entry;
  await judge(entry);
  entry.recording.draft = '还没发送的回答';
  pauseJournalQuestions(entry);
  const notebook = getJournalNotebook(state);
  notebook.draft = '另一篇没写完的记录';
  notebook.drafts[entry.id] = '今天有点受启发\n原来的记录也还没写完';
  assert.equal(persistState(state), true);
  const restored = loadState({ ...seed, revision: seed.revision + 1 });
  assert.deepEqual(getJournalNotebook(restored), notebook);
  const restoredEntry = restored.entries.find((item) => item.id === entry.id);
  assert.equal(restoredEntry.recording.status, 'paused');
  assert.equal(restoredEntry.recording.draft, '还没发送的回答');
  assert.equal(restoredEntry.recording.pendingQuestion.summary, entry.recording.pendingQuestion.summary);
  assert.deepEqual(journalHistory(restored, restoredEntry), journalHistory(state, entry));
});

test('Earlier chat drafts and per-record conversations migrate without losing original text or duplicating history', (t) => {
  const seed = createInitialState();
  const state = loadState(seed, { fresh: true });
  const entry = addEntry(state, { content: '一个新想法' });
  entry.conversation = {
    messages: [
      { id: 'old-note', role: 'user', intent: 'note', text: '和朋友散步时想到做一个小花园。', createdAt: entry.recordedAt },
      { id: 'old-question', role: 'user', intent: 'question', text: '为什么这么在意？', createdAt: entry.recordedAt },
      { id: 'old-answer', role: 'assistant', content: {
        schemaVersion: 1, title: '原来的回答', summary: '先留住这个想法。', sourceIds: [entry.id], blocks: [],
      }, createdAt: entry.recordedAt },
    ],
    draft: '原来还没发送的一句', paused: true, asked: ['context'], pendingQuestion: '原来的追问',
  };
  state.journalChat = {
    draft: '上一版聊天框里没写完的句子',
    messages: [
      { id: 'old-question', role: 'user', contextEntryId: entry.id, text: '为什么这么在意？' },
      { id: 'shared-answer', role: 'assistant', contextEntryId: entry.id, content: {
        schemaVersion: 1, title: '之前的回答', summary: '当时留下的一句理解。', sourceIds: [entry.id], blocks: [],
      } },
    ],
  };
  useStorage(t, state);
  const migrated = loadState(seed);
  assert.equal(getJournalNotebook(migrated).draft, '上一版聊天框里没写完的句子');
  assert.match(getJournalNotebook(migrated).drafts[entry.id], /小花园[\s\S]*原来还没发送的一句/);
  const restored = migrated.entries.find((item) => item.id === entry.id);
  assert.match(journalSearchText(restored), /小花园/);
  assert.deepEqual(journalHistory(migrated, restored).map((message) => message.id), [`${entry.id}-original`, 'old-note', 'old-question', 'old-answer', 'shared-answer']);
  const oldBody = journalInput(restored);
  saveJournalNote(migrated, `${oldBody}\n\n又想到了一个新的生活片段。`, { entryId: entry.id });
  assert.equal(restored.content, entry.content);
  assert.match(journalBody(restored), /小花园/);
  persistState(migrated);
  const reloaded = loadState(seed);
  assert.equal(journalHistory(reloaded, reloaded.entries.find((item) => item.id === entry.id)).length, 6);
});

test('Long and markup-bearing inputs remain plain text without mandatory summarization', async () => {
  const state = createInitialState();
  const text = '<img src=x onerror=alert(1)>很长的记录'.repeat(1000);
  const { entry } = saveJournalNote(state, text);
  await judge(entry);
  assert.equal(entry.content.length, Math.min(text.length, 32000));
  assert.equal(journalBody(entry), entry.content);
  assert.equal(journalRecord(entry).type, 'original');
  assert.equal(saveJournalNote(state, '   '), null);
  assert.equal(saveJournalNote(state, null), null);
  assert.equal(saveJournalNote(state, '一条新记录', { entryId: 'missing' }), null);
});

test('The browser judge sends only the current journal conversation to the same-origin backend', async () => {
  const state = createInitialState();
  const entry = saveJournalNote(state, '今天把书桌整理好了。').entry;
  const calls = [];
  const judgeClient = createJournalJudge({ url: '/api/journal/judge', fetchImpl: async (url, options) => {
    calls.push({ url, options });
    return { ok: true, json: async () => ({ needsQuestion: false, question: null, summary: null, mode: 'simulation' }) };
  } });
  const decision = await judgeClient.judge(entry);
  assert.equal(decision.needsQuestion, false);
  assert.equal(calls[0].url, '/api/journal/judge');
  assert.equal(calls[0].options.credentials, 'same-origin');
  assert.deepEqual(JSON.parse(calls[0].options.body), {
    entryId: entry.id, messages: [{ role: 'user', text: entry.content }], finish: false,
  });
  const unavailable = createJournalJudge({ fetchImpl: async () => ({ ok: false, status: 502 }) });
  await assert.rejects(unavailable.judge(entry), /502/);
});

test('A new note clears only its own draft while other unfinished notes stay available', () => {
  const state = createInitialState();
  const first = saveJournalNote(state, '第一篇记录').entry;
  const notebook = getJournalNotebook(state);
  notebook.drafts[first.id] = '第一篇没写完的修改';
  notebook.draft = '第二篇记录';
  const second = saveJournalNote(state, notebook.draft).entry;
  assert.notEqual(first.id, second.id);
  assert.equal(notebook.draft, '');
  assert.equal(notebook.drafts[first.id], '第一篇没写完的修改');
});