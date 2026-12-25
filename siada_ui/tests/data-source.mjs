import test from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { once } from 'node:events';
import {
  createDataSource, DatasetError, materializeDataset, validateDataset,
} from '../public/data-source.js';
import { DATA_SOURCE_URL } from '../public/source-config.js';
import { localDate, STORAGE_KEY } from '../public/data.js';
import { addEntry, loadState, persistState, reviewRange, setActionCompleted, storageKey } from '../public/state.js';
import { getReviewItem, reviewEditKey, updateReviewItem } from '../public/reviews.js';
import { createInitialState, sampleDataset, useStorage } from './fixtures.js';

test('legacy goal imports resume only paused goals', () => {
  const dataset = sampleDataset();
  dataset.workspace.goals[0].status = 'paused';
  assert.equal(materializeDataset(dataset).goals[0].status, 'active');
  assert.equal(dataset.workspace.goals[0].status, 'paused');
});

test('The workspace loader uses one configured URL and returns the validated sample collections', async () => {
  const calls = [];
  const dataset = sampleDataset();
  const source = createDataSource({ fetchImpl: async (...args) => {
    calls.push(args);
    return new Response(JSON.stringify(dataset));
  } });
  const state = await source.load();
  assert.equal(calls.length, 1);
  assert.equal(calls[0][0], DATA_SOURCE_URL);
  assert.equal(calls[0][1].credentials, 'same-origin');
  assert.equal(state.entries.length, dataset.workspace.entries.length);
  assert.equal(state.reviewCards.length, dataset.workspace.reviewCards.length);
  assert.ok(!Object.hasOwn(state, 'suggestions'));
  assert.ok(!Object.hasOwn(state, 'preferences'));
  assert.equal(state.simulation.artifacts['g-portfolio'].body, dataset.workspace.simulation.artifacts['g-portfolio'].body);
});

test('Changing only the source URL can load the same contract from a local HTTP backend', async (t) => {
  const dataset = sampleDataset();
  dataset.datasetId = 'alternative-workspace';
  delete dataset.clock;
  dataset.workspace.reviewCards[0].versions.daily.title = '来自另一份工作空间的经历';
  const requests = [];
  const server = createServer((request, response) => {
    requests.push(request.url);
    response.writeHead(200, { 'Content-Type': 'application/json' });
    response.end(JSON.stringify(dataset));
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(() => new Promise((resolve) => server.close(resolve)));
  const state = await createDataSource({ url: `http://127.0.0.1:${server.address().port}/api/workspace` }).load();
  assert.deepEqual(requests, ['/api/workspace']);
  assert.equal(state.datasetId, 'alternative-workspace');
  assert.ok(state.reviewCards[0].versions.daily.includes('来自另一份工作空间的经历'));
  assert.equal(state.entries[0].occurredAt, dataset.workspace.entries[0].occurredAt, 'Backend dates are never shifted');
});

test('Request, JSON and protocol failures reject explicitly without silently returning sample content', async () => {
  const examples = [
    () => new Response('Unavailable', { status: 503 }),
    () => new Response('not JSON'),
    () => { const data = sampleDataset(); data.workspace.reviewCards[0].versions.daily.blocks[0].type = 'unknown'; return new Response(JSON.stringify(data)); },
    () => { throw new Error('Network failure'); },
  ];
  for (const response of examples) {
    let requests = 0;
    const source = createDataSource({ fetchImpl: async () => { requests += 1; return response(); } });
    await assert.rejects(() => source.load());
    assert.equal(requests, 1);
  }
});

test('A failed request can retry through the same adapter and cancellation is preserved', async () => {
  let requests = 0;
  const source = createDataSource({ fetchImpl: async (_, { signal }) => {
    signal?.throwIfAborted();
    return ++requests === 1 ? new Response('', { status: 500 }) : new Response(JSON.stringify(sampleDataset()));
  } });
  await assert.rejects(() => source.load(), DatasetError);
  assert.equal((await source.load()).datasetId, 'siada-personal-space');
  const controller = new AbortController();
  controller.abort();
  await assert.rejects(() => source.load({ signal: controller.signal }), { name: 'AbortError' });
});

test('The envelope rejects broken entity links, missing goal domains and future review evidence', () => {
  const mutations = [
    (data) => { data.schemaVersion = 2; },
    (data) => { data.workspace.entries.push(structuredClone(data.workspace.entries[0])); },
    (data) => { data.workspace.actions[0].goalId = 'missing-goal'; },
    (data) => { data.workspace.goals[0].category = ''; },
    (data) => { data.workspace.entries[0].kind = '未定义输入'; },
    (data) => { data.workspace.entries.find((entry) => entry.id === 'e-listening-before').occurredAt = '2027-01-01T12:00:00'; },
  ];
  for (const mutate of mutations) {
    const data = sampleDataset();
    mutate(data);
    assert.throws(() => validateDataset(data));
  }
});

test('Sample dates shift as one set only on first load, and stay stable after a later refresh', (t) => {
  const data = sampleDataset();
  const first = loadState(materializeDataset(data, new Date('2026-10-21T12:00:00')));
  useStorage(t, first);
  const next = loadState(materializeDataset(data, new Date('2026-10-23T12:00:00')));
  assert.equal(next.sampleDate, '2026-10-21');
  assert.equal(next.entries[0].occurredAt, first.entries[0].occurredAt);
  assert.equal(next.actions[0].scheduledAt, first.actions[0].scheduledAt);
  assert.equal(localDate(next.entries.find((entry) => entry.id === 'e-family-today').occurredAt), first.sampleDate);
  assert.equal(data.workspace.entries[0].occurredAt, '2026-10-21T10:42:00', 'The fixture file remains immutable');
});

test('A dataset upgrade updates generated content and templates while preserving raw records and user overrides', (t) => {
  const state = createInitialState();
  const range = reviewRange('weekly');
  const item = getReviewItem(state, 'r-listening', range);
  updateReviewItem(state, item.id, range, '# 这是我保存的理解');
  setActionCompleted(state, 'a-gathering-guests', true);
  state.entries[0].content = '我的原始记录必须保留。';
  state.entries[0].important = true;
  const userEntry = addEntry(state, { content: '新增的用户内容。' });
  useStorage(t, state);
  const dataset = sampleDataset();
  dataset.revision += 1;
  dataset.workspace.reviewCards[0].revision = 2;
  dataset.workspace.reviewCards[0].versions.weekly.title = '模型后来生成的新版本';
  dataset.workspace.reviewCards[1].revision = 2;
  dataset.workspace.reviewCards[1].versions.weekly.title = '新的模型解释';
  dataset.workspace.simulation.artifacts.default.title = '升级后的草稿';
  dataset.workspace.goals[0].title = '数据集升级后的目标标题';
  const loaded = loadState(materializeDataset(dataset));
  assert.equal(loaded.entries.find((entry) => entry.id === state.entries[1].id).content, '我的原始记录必须保留。');
  assert.ok(loaded.entries.some((entry) => entry.id === userEntry.id));
  assert.equal(loaded.actions.find((action) => action.id === 'a-gathering-guests').status, 'done');
  assert.equal(loaded.simulation.artifacts.default.title, '升级后的草稿');
  assert.equal(loaded.goals[0].title, '数据集升级后的目标标题');
  const corrected = getReviewItem(loaded, item.id, range);
  assert.equal(corrected.content, '# 这是我保存的理解');
  assert.equal(corrected.hasNewVersion, true);
  assert.ok(getReviewItem(loaded, 'r-judgment', range).content.includes('新的模型解释'));
  assert.equal(persistState(loaded), true);
  assert.equal(getReviewItem(loadState(materializeDataset(dataset)), item.id, range).content, '# 这是我保存的理解');
});

test('Different data spaces retain independent browser overrides', (t) => {
  const saved = createInitialState();
  saved.goals[0].title = '原空间的用户目标';
  const storage = useStorage(t, saved);
  const data = sampleDataset();
  data.datasetId = 'another-personal-space';
  const loaded = loadState(materializeDataset(data));
  assert.notEqual(loaded.goals[0].title, '原空间的用户目标');
  assert.notEqual(storageKey(loaded), STORAGE_KEY);
  persistState(loaded);
  assert.equal(JSON.parse(storage.get(STORAGE_KEY)).goals[0].title, '原空间的用户目标');
});

test('Legacy fixed-field corrections and confirmations migrate without losing content or reintroducing fixed render semantics', (t) => {
  const state = createInitialState();
  const range = reviewRange('weekly');
  state.version = 2;
  delete state.baseline;
  const content = state.reviewCards[0].versions.weekly;
  state.reviewHighlights = [{
    id: 'r-listening', anchorId: 'e-listening-today', sourceIds: state.reviewCards[0].sourceIds,
    topic: '沟通与关系', category: '生活', kind: '新的尝试', priority: 100,
    versions: { weekly: { title: '旧版理解', event: '旧版的经历概述', meaning: '旧版意义', before: '以前', after: '这次', takeaway: '原来的启发' } },
  }];
  delete state.reviewCards;
  const key = reviewEditKey(range, 'r-listening');
  state.reviewEdits[key] = {
    title: '用户原有的理解', event: '用户校正的经历概述', meaning: '用户自己的意义',
    before: '', after: '', takeaway: '用户留的启发', status: 'corrected', savedAt: '2026-10-21T12:00:00Z',
  };
  state.reviewEdits[reviewEditKey(range, 'r-judgment')] = { status: 'confirmed' };
  useStorage(t, state);
  const migrated = loadState(createInitialState());
  const item = getReviewItem(migrated, 'r-listening', range);
  for (const text of ['用户原有的理解', '用户校正的经历概述', '用户自己的意义', '用户留的启发']) assert.ok(item.content.includes(text));
  assert.ok(!item.content.includes('以前'));
  assert.ok(!Object.hasOwn(getReviewItem(migrated, 'r-judgment', range), 'status'));
  assert.ok(!Object.hasOwn(migrated, 'reviewHighlights'));
  assert.ok(!Object.hasOwn(migrated.reviewEdits[key], 'meaning'));
  assert.equal(persistState(migrated), true);
  const reloaded = loadState(createInitialState());
  assert.deepEqual(getReviewItem(reloaded, 'r-listening', range).content, item.content);
  assert.equal(reloaded.entries.length, migrated.entries.length);
});

test('Unreadable browser state is retained and reported instead of being overwritten by sample data', (t) => {
  const state = createInitialState();
  const storage = useStorage(t);
  storage.set(STORAGE_KEY, '{"incomplete":');
  assert.throws(() => loadState(state));
  assert.equal(storage.get(STORAGE_KEY), '{"incomplete":');
});