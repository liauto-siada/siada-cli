import test from 'node:test';
import assert from 'node:assert/strict';
import { createJournalClient, entryFromResponse, applyRecording, pendingRecordingFromResponse } from '../public/journal-client.js';
import { localDate, formatDate } from '../public/data.js';

const detail = {
  entry: { id: 1, record_type: 'raw', content: '原话', tags: [], occurred_time: null,
    create_time: '2026-10-21 14:30:00', important: false, important_meaning: '',
    recording_session_path: null },
  sources: [], recording: null,
};
const snapshot = {
  recordingRunId: 'run-1', inputSequence: 1, status: 'awaiting', phase: 'question',
  messages: [{ sequence: 1, role: 'user', content: '原话', created_at: '2026-10-21 14:30:00' }],
  question: { interactionId: 'question-1', prompt: '具体发生了什么？' }, result: null,
};

test('a timed out import recovers its receipt without uploading again', async () => {
  const calls = [];
  let checking = false;
  const client = createJournalClient({ fetchImpl: async (path, init) => {
    calls.push([path, init.method]);
    if (calls.length === 1) throw new DOMException('timeout', 'TimeoutError');
    if (calls.length === 2) return Response.json({ code: 'request_not_found' }, { status: 404 });
    return Response.json(detail);
  } });
  const result = await client.create({ requestId: 'import-1', content: 'test', saveMode: 'raw' },
    () => { checking = true; });
  assert.equal(result.entry.id, '1');
  assert.equal(checking, true);
  assert.deepEqual(calls, [['/api/entries', 'POST'], ['/api/requests/import-1', 'GET'], ['/api/requests/import-1', 'GET']]);
});

test('Authoritative records preserve unknown event time and reject malformed fields', () => {
  const entry = entryFromResponse(detail);
  assert.equal(entry.occurredAt, null);
  assert.equal(localDate(entry.occurredAt), '');
  assert.equal(formatDate(entry.occurredAt), '发生时间未知');
  assert.equal(entry.recordedAt, '2026-10-21T14:30:00');
  assert.throws(() => entryFromResponse({ ...detail, entry: { ...detail.entry, important: 1 } }));
  assert.throws(() => entryFromResponse({ ...detail, entry: { ...detail.entry, record_type: 'guess' } }));
});

test('Migrated cloud images are accepted through same-origin entry routes', () => {
  const url = '/api/entries/42/images/00000000-0000-0000-0000-000000000001';
  assert.deepEqual(entryFromResponse({ ...detail, images: [url, 'https://example.com/asset'] }).images, [url]);
});

test('Lost create responses recover the durable receipt and do not establish SSE for ordinary records', async () => {
  const urls = [];
  const client = createJournalClient({
    fetchImpl: async (url, options) => {
      urls.push(url);
      if (options.method === 'POST') throw new Error('lost response');
      return { ok: true, json: async () => url.startsWith('/api/requests/')
        ? { entry: detail.entry, needsQuestion: false, runId: 'run-1' } : detail };
    },
    EventSourceImpl: class { constructor() { throw new Error('Ordinary records must not subscribe'); } },
  });
  const saved = await client.create({ requestId: 'request-1', content: '原话' });
  assert.equal(saved.recordingId, null);
  assert.equal(saved.entry.id, '1');
  assert.deepEqual(urls, ['/api/entries', '/api/requests/request-1']);
});

test('SSE readiness and close belong to the recording subscription and never cancel the run', async () => {
  const sources = [];
  class Source {
    constructor(url) { this.url = url; sources.push(this); }
    close() { this.closed = true; }
  }
  const client = createJournalClient({ EventSourceImpl: Source,
    fetchImpl: async () => { throw new Error('Closing a view must not issue a command'); } });
  const entry = entryFromResponse(detail);
  applyRecording(entry, snapshot);
  entry.recording.draft = '尚未提交';
  let updates = 0;
  client.subscribe(entry, () => updates++, (error) => { throw error; });
  sources[0].onmessage({ data: JSON.stringify({ type: 'subscription.ready' }) });
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(entry.recording.ready, true);
  assert.equal(entry.recording.draft, '尚未提交');
  assert.equal(updates, 1);
  client.unsubscribe(entry.id);
  assert.equal(sources[0].closed, true);
  assert.match(sources[0].url, /recordingRunId=run-1/);
});

test('Older recording snapshots cannot replace an accepted newer answer', () => {
  const entry = entryFromResponse(detail);
  applyRecording(entry, { ...snapshot, inputSequence: 2, status: 'checking' });
  assert.equal(applyRecording(entry, snapshot), false);
  assert.equal(entry.recording.revision, 2);
});

test('Question previews only display for the active input and leave answers disabled until commit', async () => {
  const sources = [];
  const client = createJournalClient({ EventSourceImpl: class {
    constructor() { sources.push(this); }
    close() {}
  } });
  const checking = { ...snapshot, inputSequence: 2, status: 'checking', question: null };
  const entry = pendingRecordingFromResponse(checking);
  const previews = [];
  client.subscribe(entry, () => {}, (error) => { throw error; }, (text) => previews.push(text));
  const event = (data) => sources[0].onmessage({ data: JSON.stringify(data) });
  const delta = { type: 'recording.question_preview', runId: 'run-1', inputSequence: 2 };
  event({ ...delta, inputSequence: 1, text: '上一轮' });
  event({ ...delta, text: '这次' });
  event({ ...delta, text: '这次有什么变化' });
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(previews, ['这次', '这次有什么变化']);
  assert.equal(entry.recording.pendingQuestion, null);
  assert.equal(entry.recording.status, 'checking');
  event({ type: 'recording.snapshot', run: { ...snapshot, inputSequence: 2 } });
  event({ ...delta, text: '已经结束的流' });
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(previews, ['这次', '这次有什么变化']);
  assert.equal(entry.recording.pendingQuestion, snapshot.question.prompt);
  assert.equal(entry.recording.status, 'awaiting');
});

test('Completed organized records remain readable after their live run is lost on restart', async () => {
  const archived = {
    ...detail,
    entry: { ...detail.entry, record_type: 'organized', recording_session_path: '/recordings/snapshot.jsonl' },
    recording: { ...snapshot, recordingRunId: null, status: 'complete', phase: 'summary', question: null },
  };
  const client = createJournalClient({
    fetchImpl: async (url) => ({ ok: true, json: async () => url.startsWith('/api/entries?')
      ? { items: [detail, archived], total: 2 } : archived }),
  });
  const listing = await client.list();
  assert.equal(listing.entries.length, 2);
  const restored = await client.detail(1);
  assert.equal(restored.recording.id, null);
  assert.equal(restored.recording.status, 'complete');
  assert.equal(restored.recording.messages[0].id, '1:snapshot:1');
  assert.equal(restored.recording.messages[0].text, '原话');
  assert.throws(() => entryFromResponse({
    ...archived, recording: { ...archived.recording, status: 'awaiting' },
  }), /整理状态响应格式无效/);
  assert.throws(() => entryFromResponse({
    ...detail, recording: archived.recording,
  }), /整理状态响应格式无效/);
});

test('Question admission returns the durable recording identity before reading its state', async () => {
  const urls = [];
  const client = createJournalClient({
    fetchImpl: async (url, options) => {
      urls.push(url);
      return { ok: true, json: async () => options.method === 'POST'
        ? { entry: null, needsQuestion: true, recordingRunId: 'run-1' }
        : { ...snapshot, entryMetadata: { important: true, important_meaning: '值得记住' } } };
    },
  });
  const pending = await client.create({ requestId: 'question', content: '原话' });
  assert.equal(pending.entry, null);
  assert.equal(pending.recordingId, 'recording:run-1');
  assert.deepEqual(urls, ['/api/entries']);
  const recording = await client.detail(pending.recordingId);
  assert.equal(recording.pendingRecording, true);
  assert.equal(recording.whyImportant, '值得记住');
  assert.deepEqual(urls, ['/api/entries', '/api/recording-runs/run-1']);
});

test('Pending conversations are restored separately from the authoritative entry count', async () => {
  const client = createJournalClient({
    fetchImpl: async () => ({ ok: true, json: async () => ({
      items: [], total: 0, pendingRecordings: [snapshot],
    }) }),
  });
  const listing = await client.list();
  assert.equal(listing.entries.length, 0);
  assert.equal(listing.total, 0);
  assert.equal(listing.pendingEntries[0].recording.id, 'run-1');
});

test('A completed pending subscription publishes the organized entry and closes its original subscription', async () => {
  const sources = [];
  class Source {
    constructor() { sources.push(this); }
    close() { this.closed = true; }
  }
  const completed = { ...snapshot, status: 'complete', phase: 'summary', question: null,
    result: { entry: { id: 2 } } };
  const client = createJournalClient({
    EventSourceImpl: Source,
    fetchImpl: async (url) => ({ ok: true, json: async () => url.startsWith('/api/entries/')
      ? { entry: { ...detail.entry, id: 2, record_type: 'organized',
        content: '整理后的内容', recording_session_path: '/synthetic/snapshot.jsonl' }, recording: completed }
      : completed }),
  });
  const pending = pendingRecordingFromResponse(snapshot);
  let updated;
  client.subscribe(pending, (entry) => { updated = entry; }, (error) => { throw error; });
  sources[0].onmessage({ data: JSON.stringify({ type: 'recording.updated' }) });
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(updated.id, '2');
  assert.equal(updated.recordType, 'organized');
  assert.equal(updated.pendingRecording, undefined);
  assert.equal(sources[0].closed, true);
});

test('A replaced subscription ignores a late status response from its former view', async () => {
  const sources = [];
  class Source {
    constructor() { sources.push(this); }
    close() {}
  }
  let resolve;
  const response = new Promise((done) => { resolve = done; });
  const client = createJournalClient({
    EventSourceImpl: Source,
    fetchImpl: async () => ({ ok: true, json: async () => response }),
  });
  const entry = entryFromResponse(detail);
  applyRecording(entry, snapshot);
  let updates = 0;
  client.subscribe(entry, () => updates++, (error) => { throw error; });
  sources[0].onmessage({ data: JSON.stringify({ type: 'recording.updated' }) });
  await new Promise((done) => setImmediate(done));
  client.subscribe(entry, () => updates++, (error) => { throw error; });
  resolve({ ...snapshot, inputSequence: 2, status: 'complete' });
  await new Promise((done) => setImmediate(done));
  assert.equal(updates, 0);
  assert.equal(entry.recording.revision, 1);
  client.close();
});