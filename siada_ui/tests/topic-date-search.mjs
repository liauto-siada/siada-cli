import test from 'node:test';
import assert from 'node:assert/strict';
import { createProductionClient } from '../public/production-client.js';

function harness(items) {
  let failure = '';
  const client = createProductionClient({
    request: async (path) => {
      if (path === '/api/topics/navigation') return { items: [] };
      if (failure) throw new Error(failure);
      return { items };
    },
    route: () => ['journal'], render: () => {}, notify: () => {}, updateEntry: () => {},
  });
  return { client, fail: (message) => { failure = message; } };
}

test('recent rail limits the complete index to ten and date selection includes all matching topics', async () => {
  const items = Array.from({ length: 12 }, (_, index) => ({
    id: 12 - index, name: `Topic ${12 - index}`, updated_at: '2026-11-18 12:00:00',
  }));
  items.push({ id: 13, name: 'Adjacent day', updated_at: '2026-11-17 23:59:59' });
  const { client } = harness(items);
  await client.refresh();
  const recent = client.topicRail();
  assert.equal((recent.match(/class="topic-rail-link"/g) || []).length, 10);
  assert.ok(recent.indexOf('Topic 12</a>') < recent.indexOf('Topic 11</a>'));
  assert.doesNotMatch(recent, /Topic 2<\/a>|Adjacent day/);
  const dated = client.topicRail('2026-11-18');
  assert.match(dated, /2026年11月18日在想的事/);
  assert.equal((dated.match(/class="topic-rail-link"/g) || []).length, 12);
  assert.doesNotMatch(dated, /Adjacent day/);
  assert.equal(client.topicRail(), recent);
});

test('empty date and empty index show distinct messages and topic names remain escaped', async () => {
  const { client } = harness([{ id: 1, name: '<img onerror="bad">', updated_at: '2026-01-02 00:00:00' }]);
  await client.refresh();
  assert.match(client.topicRail('2026-01-02'), /&lt;img onerror=&quot;bad&quot;&gt;/);
  assert.match(client.topicRail('2026-01-01'), /2026年1月1日在想的事.*这一天没有更新的主题/s);
  assert.doesNotMatch(client.topicRail('2026-01-01'), /topic-rail-link/);
  const empty = harness([]);
  await empty.client.refresh();
  assert.match(empty.client.topicRail(), /主题会随着记录逐渐形成/);
});

test('loading and read errors do not present stale topics as the selected day and retry recovers', async () => {
  const { client, fail } = harness([{ id: 1, name: 'Saved', updated_at: '2026-11-18 12:00:00' }]);
  assert.match(client.topicRail('2026-11-18'), /role="status"/);
  await client.refresh();
  fail('Index <unavailable>');
  await client.refresh();
  assert.match(client.topicRail('2026-11-18'), /role="alert">Index &lt;unavailable&gt;/);
  assert.doesNotMatch(client.topicRail('2026-11-18'), /topic-rail-link|这一天没有更新/);
  fail('');
  await client.click({ dataset: { action: 'fp-reload' } });
  assert.match(client.topicRail('2026-11-18'), /href="#topics\/1">Saved/);
});