import test from 'node:test';
import assert from 'node:assert/strict';
import { createReviewGenerationStatus } from '../public/review-generation.js';

const run = (status, id = 'run-1', extra = {}) => ({
  run_id: id, review_type: 'daily', start_date: '2026-11-19', status, ...extra,
});
const flush = () => new Promise((resolve) => setImmediate(resolve));

function harness(results) {
  const timers = new Map();
  const paths = [];
  const completions = [];
  let sequence = 0;
  const client = createReviewGenerationStatus({
    request: async (path) => {
      paths.push(path);
      const result = results.shift();
      if (result instanceof Error) throw result;
      return typeof result === 'function' ? result() : { run: result };
    },
    changed: () => {}, completed: (value) => completions.push(value),
    setTimeoutImpl: (callback, delay) => {
      assert.ok([2000, 3000].includes(delay));
      timers.set(++sequence, callback);
      return sequence;
    },
    clearTimeoutImpl: (id) => timers.delete(id),
  });
  return {
    client, timers, paths, completions,
    async tick() {
      const [id, callback] = timers.entries().next().value;
      timers.delete(id);
      callback();
      await flush();
    },
  };
}

test('queued and running reviews show processing, completion refreshes once without another POST', async () => {
  const h = harness([run('queued'), run('running'), run('succeeded'), run('succeeded')]);
  h.client.start('daily', '2026-11-19');
  assert.equal(h.client.view(), '');
  h.client.start('daily', '2026-11-19');
  await flush();
  assert.match(h.client.view(), /排队中/);
  assert.equal(h.client.isActive(), true);
  assert.equal(h.timers.size, 1);
  await h.tick();
  assert.match(h.client.view(), /正在生成|review-processing-spinner/);
  await h.tick();
  assert.equal(h.client.isActive(), false);
  assert.equal(h.completions.length, 1);
  assert.match(h.client.view(), /生成已完成/);
  await h.tick();
  assert.equal(h.client.view(), '');
  await h.tick();
  assert.equal(h.client.view(), '');
  assert.equal(h.completions.length, 1);
  assert.ok(h.paths.every((path) => path.includes('review_type=daily&date=2026-11-19')));
  h.client.stop();
  assert.equal(h.timers.size, 0);
});

test('historical success stays hidden and dismissal leaves polling intact', async () => {
  const h = harness([run('succeeded'), run('running', 'new'), run('succeeded', 'new')]);
  h.client.start('daily', '2026-11-19');
  await flush();
  assert.equal(h.client.view(), '');
  await h.tick();
  await h.tick();
  assert.match(h.client.view(), /fr-generation-dismiss/);
  h.client.dismiss();
  assert.equal(h.client.view(), '');
  assert.equal(h.timers.size, 1);
  h.client.stop();
});

test('polling timeouts keep the task active and reconnect to its terminal result', async () => {
  const h = harness([run('running'), new Error('signal timed out'), run('succeeded')]);
  h.client.start('daily', '2026-11-19');
  await flush();
  await h.tick();
  assert.equal(h.client.isActive(), true);
  assert.match(h.client.view(), /任务可能仍在运行/);
  assert.doesNotMatch(h.client.view(), /生成失败|signal timed out/);
  await h.tick();
  assert.equal(h.completions.length, 1);
  h.client.stop();
});

test('leaving and returning resumes status, and late reads from another date are ignored', async () => {
  let resolve;
  const h = harness([() => new Promise((done) => { resolve = done; }), null, run('running'), run('succeeded')]);
  h.client.start('daily', '2026-11-18');
  h.client.stop();
  h.client.start('daily', '2026-11-19');
  await flush();
  resolve({ run: run('failed', 'old-date') });
  await flush();
  assert.equal(h.client.current(), null);
  assert.equal(h.timers.size, 1);
  await h.tick();
  h.client.stop();
  h.client.start('daily', '2026-11-19');
  await flush();
  assert.equal(h.completions.length, 1);
  h.client.stop();
});

test('a newly submitted receipt replaces prior in-flight observations and keeps one poll loop', async () => {
  let resolve;
  const h = harness([() => new Promise((done) => { resolve = done; }), run('running', 'new')]);
  h.client.start('daily', '2026-11-19');
  h.client.accept(run('queued', 'new'));
  await flush();
  resolve({ run: run('succeeded', 'old') });
  await flush();
  assert.equal(h.client.current().run_id, 'new');
  assert.equal(h.client.isActive(), true);
  assert.equal(h.completions.length, 0);
  assert.equal(h.timers.size, 1);
  h.client.stop();
});

test('service restart shows expired status and a subsequent task clears the notice', async () => {
  const h = harness([run('running'), null, run('running', 'new')]);
  h.client.start('daily', '2026-11-19');
  await flush();
  await h.tick();
  assert.match(h.client.view(), /状态已失效/);
  assert.doesNotMatch(h.client.view(), /生成已完成/);
  assert.deepEqual(h.completions, [null]);
  await h.tick();
  assert.match(h.client.view(), /正在生成/);
  assert.doesNotMatch(h.client.view(), /状态已失效/);
  h.client.stop();
});

test('failed receipts expose retry and escape error text', async () => {
  const h = harness([run('running'), run('failed', 'run-1', { message: '<script>bad</script>' })]);
  h.client.start('daily', '2026-11-19');
  await flush();
  await h.tick();
  assert.equal(h.client.isActive(), false);
  assert.match(h.client.view(), /fr-generation-retry/);
  assert.match(h.client.view(), /&lt;script&gt;/);
  assert.doesNotMatch(h.client.view(), /<script>/);
  assert.equal(h.completions.length, 1);
  h.client.stop();
});