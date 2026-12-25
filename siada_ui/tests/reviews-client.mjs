import test from 'node:test';
import assert from 'node:assert/strict';
import { createReviewsClient } from '../public/reviews-client.js';

test('Review overview keeps its header and period navigation while loading, loaded, and on error', async () => {
  let fail = false;
  const client = createReviewsClient({
    route: () => ['reviews'],
    render: () => {},
    request: async () => {
      if (fail) throw new Error('读取失败');
      return { items: [], total: 0 };
    },
  });
  const checkHeader = (content) => {
    const html = client.view();
    assert.match(html, /<header class="page-header page-heading"><h1>日报 · [^<]*月[^<]*日[^<]*<\/h1>/);
    assert.doesNotMatch(html, /← 返回/);
    assert.match(html, /^<header class="page-heading review-workspace-heading"><h1>回顾<\/h1><\/header>\s*<div class="review-toolbar report-navigation"><nav[\s\S]*选择日期[\s\S]*<\/nav><\/div>\s*<header/);
    assert.doesNotMatch(html, /#daily-plan|今日规划/);
    const periods = html.match(/aria-label="回顾周期">([\s\S]*?)<\/nav>/)[1];
    assert.deepEqual([...periods.matchAll(/<a [^>]*>([^<]+)<\/a>/g)].map(match => match[1]), ['日报', '周报', '月报']);
    assert.match(html, /href="#reviews\/daily\/\d{4}-\d{2}-\d{2}" aria-current="page">日报/);
    assert.match(html, content);
  };
  checkHeader(/正在读取回顾/);
  assert.match(client.view(), /class="review-notice" data-state="running" role="status"/);
  await client.refresh();
  checkHeader(/本期还没有日报/);
  fail = true;
  await client.refresh();
  checkHeader(/读取失败/);
  assert.match(client.view(), /class="review-notice" data-state="failed" role="alert"/);
});

test('interactive page generation uses the shared review notice for queued, running, reconnecting and failed states', async () => {
  const detail = {
    id: 7, review_type: 'daily', start_date: '2026-11-05', end_date: '2026-11-05',
    content: '# 日报', sources: [], statistics: { entries: 0, completed: 0, goals: 0, actions: [] },
  };
  const timers = new Map();
  let sequence = 0;
  let resolvePoll;
  const responses = [() => new Promise((resolve) => { resolvePoll = resolve; })];
  const client = createReviewsClient({
    route: () => ['reviews', 'daily', '2026-11-05'],
    render: () => {},
    notify: () => {},
    request: async (url, method) => {
      if (url.includes('/daily/dates?')) return { dates: [] };
      if (url.includes('/daily/by-date?')) return { review: detail };
      if (url.includes('/generation-sources?')) return { items: [] };
      if (url.includes('/interactive-page')) {
        if (method === 'POST') return { request_id: 'page-1', status: 'queued' };
        const next = responses.shift();
        if (next instanceof Error) throw next;
        return typeof next === 'function' ? next() : next;
      }
      return { items: [], total: 0 };
    },
    setTimeoutImpl: (callback) => { timers.set(++sequence, callback); return sequence; },
    clearTimeoutImpl: (id) => timers.delete(id),
  });
  const flush = () => new Promise((resolve) => setImmediate(resolve));
  const tick = async () => {
    const [id, callback] = timers.entries().next().value;
    timers.delete(id);
    callback();
    await flush();
    await flush();
  };
  await client.refresh();
  const trigger = { dataset: { action: 'fr-regenerate-page' }, disabled: false, closest: () => null };
  await client.click(trigger);
  await flush();
  assert.match(client.view(), /class="review-notice" data-state="queued" role="status"/);
  assert.match(client.view(), /data-state="queued"[^>]*>[\s\S]*排队中/);
  assert.doesNotMatch(client.view(), /<p role="status">正在生成回顾交互页面/);
  resolvePoll({ status: 'running' });
  await flush();
  await flush();
  assert.match(client.view(), /data-state="running"[^>]*>[\s\S]*正在生成交互页面/);
  responses.push(new Error('network timeout'));
  await tick();
  assert.match(client.view(), /data-state="reconnecting"[^>]*>[\s\S]*正在重新连接/);
  responses.push({ status: 'failed', error_message: '<script>bad</script>' });
  await tick();
  const failed = client.view();
  assert.match(failed, /class="review-notice" data-state="failed" role="alert"/);
  assert.match(failed, /交互页面生成失败/);
  assert.match(failed, /&lt;script&gt;bad&lt;\/script&gt;/);
  assert.doesNotMatch(failed, /<script>/);
  assert.match(failed, /data-action="fr-regenerate-page">重试生成/);
  assert.equal(timers.size, 0);
  client.stopGenerationStatus();
});

async function viewReview(content, sources, statistics) {
  const detail = { id: 1, review_type: 'daily', content, sources, statistics };
  const client = createReviewsClient({
    route: () => ['reviews', 'daily', '2026-11-05'],
    render: () => {},
    request: async (url) => url === '/api/reviews/daily/by-date?date=2026-11-05'
      ? { review: detail } : { dates: [] },
  });
  await client.refresh();
  return client.view();
}

test('period links stay anchored across month boundaries and distinguish missing sources', async () => {
  let route = ['reviews', 'daily', '2026-11-01'];
  const client = createReviewsClient({
    route: () => route, render() {},
    request: async (url) => {
      if (url.includes('generation-sources') && route[1] === 'daily') {
        throw Object.assign(new Error(), { code: 'missing_review' });
      }
      return { items: url.includes('generation-sources') ? [{ id: 1 }] : [], total: 0 };
    },
  });
  await client.refresh();
  assert.match(client.view(), /本期暂无可用于生成的随手记/);
  assert.match(client.view(), /href="#reviews\/weekly\/2026-10-26"/);
  route = ['reviews', 'weekly', '2026-10-26'];
  await client.refresh();
  assert.match(client.view(), /href="#reviews\/monthly\/2026-11-01"/);
  assert.match(client.view(), /class="button button-primary" data-action="fr-generate"/);
  assert.match(client.view(), /可使用 1 条日报/);
});

test('Daily content renders while the calendar is pending and ignores a stale detail', async () => {
  let day = '2026-11-04';
  const details = new Map();
  const requests = [];
  const client = createReviewsClient({
    route: () => ['reviews', 'daily', day],
    render() {},
    request: async (url) => {
      requests.push(url);
      if (url.includes('/daily/dates?')) return new Promise(() => {});
      assert.ok(url.startsWith('/api/reviews/daily/by-date?'), url);
      return new Promise(resolve => details.set(new URL(url, 'http://localhost').searchParams.get('date'), resolve));
    },
  });
  const review = (id, content) => ({ review: { id, content, sources: [],
    statistics: { entries: 0, completed: 0, goals: 0, actions: [] } } });
  const first = client.refresh();
  day = '2026-11-05';
  const second = client.refresh();
  details.get(day)(review(2, 'Current report'));
  await second;
  assert.match(client.view(), /Current report/);
  details.get('2026-11-04')(review(1, 'Old report'));
  await first;
  assert.match(client.view(), /Current report/);
  assert.doesNotMatch(client.view(), /Old report/);
  assert.equal(requests.length, 4);
});

test('The daily empty state displays before its generation sources arrive', async () => {
  let resolveSources;
  let startSources;
  const sourcesStarted = new Promise(resolve => { startSources = resolve; });
  const client = createReviewsClient({
    route: () => ['reviews', 'daily', '2026-11-05'],
    render() {},
    request: async (url) => {
      if (url.includes('/daily/dates?')) return { dates: [] };
      if (url.includes('/daily/by-date?')) return { review: null };
      return new Promise(resolve => { resolveSources = resolve; startSources(); });
    },
  });
  const refresh = client.refresh();
  await sourcesStarted;
  assert.match(client.view(), /本期还没有日报/);
  assert.match(client.view(), /data-action="fr-generate" disabled/);
  resolveSources({ items: [{ id: 1 }] });
  await refresh;
  assert.match(client.view(), /可使用 1 条随手记生成本期日报/);
});

test('Review references, statistics and completed actions read together in the prose', async () => {
  const html = await viewReview('今天推进了测试。[测评原文](#journal/7)', [
    { id: 7, content: 'Original source must stay in the record.' },
    { id: 8, content: 'Another original source.' },
  ], { entries: 2, completed: 1, goals: 3, actions: [{ id: 9, title: '补充测评' }] });
  const body = html.match(/<article class="card review-prose">([\s\S]*?)<\/article>/)[1];
  assert.equal((body.match(/href="#journal\/7"/g) || []).length, 1);
  assert.match(body, /href="#journal\/8"/);
  assert.match(body, /本期记录了 2 条经历，完成了 1 个行动，涉及 3 个目标/);
  assert.match(body, /已完成的行动：<a[^>]+href="#progress\/9">补充测评<\/a>/);
  assert.doesNotMatch(html, /<summary>原文依据|<summary>本期统计与完成行动|Original source|Another original/);
  assert.doesNotMatch(html, /← 返回/);
});

test('Saved review links survive deleted sources while unsafe markup stays escaped', async () => {
  const html = await viewReview('[未关联](#journal/99)\n\n<script>alert(1)</script>', [], {
    entries: 0, completed: 0, goals: 0, actions: [],
  });
  assert.match(html, /href="#journal\/99"/);
  assert.doesNotMatch(html, /<script>|原文依据：|已完成的行动：/);
  assert.match(html, /本期记录了 0 条经历，完成了 0 个行动，涉及 0 个目标/);
});