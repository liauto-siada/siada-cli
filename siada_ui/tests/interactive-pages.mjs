import test from 'node:test';
import assert from 'node:assert/strict';
import { attachInteractivePages, interactivePageView, handleInteractivePageMessage } from '../public/interactive-pages.js';
import { createProductionClient } from '../public/production-client.js';
import { createReviewsClient } from '../public/reviews-client.js';

const version = 'a'.repeat(32);
const url = `/api/interactive-pages/topic/1/${version}/index.html`;

test('generated pages use the sandbox without their own toolbar, rejecting arbitrary URLs', () => {
  const html = interactivePageView({url, title: '理解', sourceIds: [1]});
  assert.match(html, /sandbox="allow-scripts"/);
  assert.match(html, /class="interactive-page-status"><div class="review-notice" data-state="running" role="status"/);
  assert.match(html, /正在打开交互页面/);
  assert.doesNotMatch(html, /显示原文字|interactive-page-toolbar/);
  assert.equal(interactivePageView({url: 'javascript:alert(1)'}), '');
});

test('notebook requests text previews only for topics without a usable interactive thumbnail', async () => {
  const topics = [
    { id: 1, name: 'Interactive', entryCount: 2, has_interactive_page: true, interactive_page_url: url },
    { id: 2, name: 'Text', content_path: 'body.md', has_interactive_page: false },
    { id: 3, name: 'Stale URL', entryCount: 1, has_interactive_page: false,
      interactive_page_url: `/api/interactive-pages/topic/3/${version}/index.html` },
    { id: 4, name: 'Missing URL', entryCount: 1, has_interactive_page: true },
    { id: 5, name: 'Imported', entryCount: 1, has_interactive_page: true,
      interactive_page_url: `/api/interactive-pages/topic/19/${version}/index.html` },
    { id: 6, name: 'Empty', entryCount: 0 },
  ];
  const batches = [];
  const client = createProductionClient({
    route: () => ['topics', 'tags'], render() {}, notify() {},
    request: async (path, method, body) => {
      if (path === '/api/topics') return { items: topics };
      if (path === '/api/topics/navigation') return { items: [] };
      batches.push({ path, method, body });
      return { previews: { 2: null, 3: null, 4: null } };
    },
  });
  await client.refresh();
  assert.deepEqual(batches, [{
    path: '/api/topics/previews', method: 'POST', body: { topicIds: [2, 3, 4] },
  }]);
  const html = client.view();
  assert.equal((html.match(/class="notebook-page-thumbnail"/g) || []).length, 2);
  assert.match(html, /title="Interactive"[\s\n]+loading="lazy"/);
  assert.match(html, /\/topic\/19\/a{32}\/index.html" title="Imported"/);
  assert.deepEqual([...html.matchAll(/data-topic-preview="(\d+)"/g)].map((match) => match[1]), ['2', '3', '4']);

  topics.splice(1);
  batches.length = 0;
  await client.refresh();
  assert.deepEqual(batches, []);
});

test('source navigation requires the current iframe, version and allowed source', () => {
  const source = {};
  const status = {};
  const frame = {
    contentWindow: source, dataset: {version, sources: '1 2'}, style: {},
    closest: () => ({querySelector: () => status}),
  };
  const root = {querySelectorAll: () => [frame]};
  const visited = [];
  const receive = (data, sender = source) => handleInteractivePageMessage({data, source: sender}, root, (hash) => visited.push(hash));
  assert.equal(receive({type: 'journal-page-source', version, id: '9'}), false);
  assert.equal(receive({type: 'journal-page-source', version, id: '1'}, {}), false);
  assert.equal(receive({type: 'journal-page-source', version: 'old', id: '1'}), false);
  assert.equal(receive({type: 'journal-page-source', version, id: '1'}), true);
  assert.deepEqual(visited, ['journal/1']);
  assert.equal(receive({type: 'journal-page-resize', version, height: Infinity}), false);
  receive({type: 'journal-page-resize', version, height: 300});
  assert.equal(frame.style.height, '480px');
  receive({type: 'journal-page-resize', version, height: 1725});
  for (let i = 0; i < 10; i++) {
    receive({type: 'journal-page-resize', version, height: parseFloat(frame.style.height)});
  }
  assert.equal(frame.style.height, '1725px');
  receive({type: 'journal-page-resize', version, height: 20000});
  assert.equal(frame.style.height, '12000px');
});

test('source navigation without a saved allowlist waits for validation and the current iframe', async () => {
  const frame = {contentWindow: {}, dataset: {version}, isConnected: true, closest: () => ({
    querySelector: () => ({}),
  })};
  const root = {querySelectorAll: () => [frame]};
  const visited = [];
  let complete;
  const check = (id) => new Promise((resolve) => { complete = () => resolve(id === '3'); });
  const receive = (id) => handleInteractivePageMessage({
    source: frame.contentWindow, data: {type: 'journal-page-source', version, id},
  }, root, (hash) => visited.push(hash), check);

  assert.equal(receive('4'), true);
  complete();
  await Promise.resolve();
  assert.deepEqual(visited, []);
  receive('3');
  frame.isConnected = false;
  complete();
  await Promise.resolve();
  assert.deepEqual(visited, []);
  frame.isConnected = true;
  receive('3');
  complete();
  await Promise.resolve();
  assert.deepEqual(visited, ['journal/3']);
});

test('topic defaults to interactive content and text route retains the existing editor and references', async () => {
  let route = ['topics', '1'];
  const snapshot = {
    status: 'ready', content: '# 理解\n\n已有正文', sourceIds: ['1'],
    topic: {id: 1, name: '理解', entryCount: 1, entries: [{id: 1, content: '原话'}],
      has_interactive_page: true, interactive_page_url: url},
  };
  const client = createProductionClient({
    route: () => route, render: () => {}, notify: () => {},
    request: async (path) => path === '/api/topics' ? {items: [snapshot.topic]} : snapshot,
  });
  await client.refresh();
  assert.match(client.view(), /interactive-page-frame/);
  assert.doesNotMatch(client.view(), /topic-reading-content/);
  const heading = client.view().match(/<header class="page-heading topic-heading">([\s\S]*?)<\/header>/)[1];
  assert.match(client.view(), /class="detail-page-toolbar"[\s\S]*data-action="fp-edit">[\s\S]*<div id="topic-more-menu"/);
  assert.doesNotMatch(heading, /topic-reading-views/);
  assert.match(client.view(), /href="#topics\/1" aria-current="page">交互页<\/a>/);
  assert.match(client.view(), /href="#topics\/1\/text">原文<\/a>/);
  route = ['topics', '1', 'text'];
  await client.refresh();
  assert.doesNotMatch(client.view(), /interactive-page-frame/);
  assert.match(client.view(), /已有正文/);
  assert.match(client.view(), /#journal\/1/);
  assert.match(client.view(), /href="#topics\/1">交互页<\/a>/);
  assert.match(client.view(), /href="#topics\/1\/text" aria-current="page">原文<\/a>/);
  route = ['topics', '1'];
  await client.refresh();
  assert.match(client.view(), /interactive-page-frame/);
  await client.click({dataset: {action: 'fp-edit'}});
  assert.match(client.view(), /data-form="fp-save-content"/);
  assert.doesNotMatch(client.view(), /topic-reading-views|interactive-page-frame/);
});

test('topic tabs survive pending text, late responses, errors and retries', async () => {
  let route = ['topics', '1'];
  const pending = [];
  const topic = { id: 1, name: '当前主题', entryCount: 1, has_interactive_page: true, interactive_page_url: url };
  const client = createProductionClient({
    route: () => route, render: () => {}, notify: () => {},
    request: async path => path.includes('/reading?view=text')
      ? new Promise((resolve, reject) => pending.push({ resolve, reject }))
      : { topic, items: [] },
  });
  await client.refresh();
  route = ['topics', '1', 'text'];
  const slow = client.refresh();
  assert.match(client.view(), /当前主题[^]*topic-reading-views[^]*aria-current="page">原文[^]*正在读取/);
  assert.doesNotMatch(client.view(), /interactive-page-frame|data-topic-history/);
  route = ['topics', '1'];
  await client.refresh();
  pending.shift().resolve({ status: 'ready', content: '过期正文' });
  await slow;
  assert.match(client.view(), /interactive-page-frame/);
  route = ['topics', '1', 'text'];
  const failed = client.refresh();
  pending.shift().reject(new Error('网络异常'));
  await failed;
  assert.match(client.view(), /topic-reading-views[^]*网络异常[^]*重新加载/);
  const retry = client.refresh();
  assert.match(client.view(), /topic-reading-views[^]*正在读取/);
  pending.shift().resolve({ status: 'ready', content: '新正文' });
  await retry;
  assert.match(client.view(), /新正文/);
  route = ['topics', '2'];
  assert.doesNotMatch(client.view(), /当前主题|topic-reading-views|新正文/);
});

test('reviews keep icon actions above the interactive and text views', async () => {
  let route = ['reviews', 'daily', '2026-11-05'];
  const snapshot = {
    id: 1, review_type: 'daily', start_date: '2026-11-05', content: '回顾正文',
    sources: [{id: 1}], statistics: {entries: 1, completed: 0, goals: 0, actions: []},
    has_interactive_page: true,
    interactive_page_url: `/api/interactive-pages/review/1/${version}/index.html`,
  };
  const client = createReviewsClient({
    route: () => route, render: () => {},
    request: async (path) => path === '/api/reviews/daily/by-date?date=2026-11-05'
      ? { review: snapshot } : { dates: ['2026-11-05'] },
  });
  await client.refresh();
  let heading = client.view().match(/<header class="page-header page-heading">([\s\S]*?)<\/header>/)[1];
  assert.match(heading, /page-content-actions/);
  assert.match(heading, /class="icon-button" aria-label="编辑回顾" href="#reviews\/daily\/2026-11-05\/edit"><svg/);
  assert.match(heading, /aria-label="重新生成交互页面" data-action="fr-regenerate-page"><svg/);
  assert.match(heading, /aria-label="更多回顾操作"[^>]*popovertarget="review-more"><svg/);
  assert.doesNotMatch(heading, /topic-reading-views/);
  assert.match(client.view(), /href="#reviews\/daily\/2026-11-05" aria-current="page">交互页<\/a>\s*<a href="#reviews\/daily\/2026-11-05\/text">原文<\/a>/);
  assert.doesNotMatch(client.view(), /刷新回顾|data-action="fr-reload"/);
  assert.match(client.view(), /interactive-page-frame/);
  route = ['reviews', 'daily', '2026-11-05', 'text'];
  const textRequest = client.refresh();
  assert.match(client.view(), /review-more-trigger[^]*topic-reading-views[^]*aria-current="page">原文[^]*正在读取回顾/);
  assert.doesNotMatch(client.view(), /interactive-page-frame|回顾正文/);
  await textRequest;
  heading = client.view().match(/<header class="page-header page-heading">([\s\S]*?)<\/header>/)[1];
  assert.match(client.view(), /href="#reviews\/daily\/2026-11-05">交互页<\/a>\s*<a href="#reviews\/daily\/2026-11-05\/text" aria-current="page">原文<\/a>/);
  assert.match(heading, /aria-label="编辑回顾"/);
  assert.match(client.view(), /回顾正文/);
  assert.doesNotMatch(client.view(), /interactive-page-frame|显示原文字/);
  route = ['reviews', 'daily', '2026-11-05'];
  const pageRequest = client.refresh();
  assert.match(client.view(), /aria-current="page">交互页[^]*正在读取回顾/);
  assert.doesNotMatch(client.view(), /interactive-page-frame|回顾正文/);
  await pageRequest;
  assert.match(client.view(), /interactive-page-frame/);
  route = ['reviews', 'daily', '2026-11-06'];
  assert.doesNotMatch(client.view(), /topic-reading-views|review-more-trigger|interactive-page-frame/);
  route = ['reviews', 'daily', '2026-11-05', 'edit'];
  await client.refresh();
  assert.match(client.view(), /data-form="fr-content-edit"/);
  assert.match(
    client.view(),
    /href="#reviews\/daily\/2026-11-05\/text" data-detail-back>← <span data-detail-back-label>返回回顾<\/span><\/a>/,
  );
  assert.doesNotMatch(client.view(), /interactive-page-frame|topic-reading-views/);
  snapshot.has_interactive_page = false;
  route = ['reviews', 'daily', '2026-11-05', 'text'];
  await client.refresh();
  assert.doesNotMatch(client.view(), /topic-reading-views/);
  assert.match(client.view(), /aria-label="生成交互页面"/);
});

test('page errors retain details and log only messages from the current page', (t) => {
  const log = t.mock.method(console, 'error', () => {});
  const source = {};
  const status = {hidden: true};
  const frame = {
    contentWindow: source, dataset: {version, sources: '1'}, style: {},
    closest: () => ({querySelector: () => status}),
    getAttribute: () => url,
  };
  const root = {querySelectorAll: () => [frame]};
  const error = {
    kind: 'error', message: 'Synthetic failure', filename: 'page.js',
    line: 12, column: 4, stack: 'Error: Synthetic failure\nat page.js:12:4',
  };
  const receive = (data, sender = source) =>
    handleInteractivePageMessage({data, source: sender}, root, () => {});
  assert.equal(receive({type: 'journal-page-error', version, error}, {}), false);
  assert.equal(receive({type: 'journal-page-error', version: 'old', error}), false);
  assert.equal(log.mock.callCount(), 0);
  assert.equal(receive({type: 'journal-page-error', version, error}), true);
  assert.deepEqual(JSON.parse(frame.dataset.error), error);
  assert.match(status.innerHTML, /class="review-notice" data-state="failed" role="alert"/);
  assert.match(status.innerHTML, /交互页面暂时无法完整运行/);
  assert.match(status.innerHTML, /可切换到文字视图继续查看/);
  assert.deepEqual(log.mock.calls[0].arguments, [
    '[Siada interactive page]', {url, version, error},
  ]);
  assert.equal(status.hidden, false);
  receive({type: 'journal-page-ready', version});
  assert.equal(status.hidden, false);
  receive({type: 'journal-page-error', version, error: {
    message: 'x'.repeat(9000), stack: {}, line: -1, column: Infinity,
  }});
  assert.deepEqual(JSON.parse(frame.dataset.error), {message: 'x'.repeat(8000)});
  receive({type: 'journal-page-error', version});
  assert.deepEqual(JSON.parse(frame.dataset.error), {});
});

test('extension errors retain diagnostics without failing the page before or after readiness', (t) => {
  const log = t.mock.method(console, 'error', () => {});
  const source = {};
  const status = {hidden: false, textContent: '正在打开互动页面…'};
  const frame = {
    contentWindow: source, dataset: {version, sources: '1'},
    closest: () => ({querySelector: () => status}), getAttribute: () => url,
  };
  const root = {querySelectorAll: () => [frame]};
  const receive = (data) => handleInteractivePageMessage({data, source}, root, () => {});
  const extensionErrors = [
    {kind: 'unhandledrejection', message: 'Failed to connect to MetaMask',
      stack: 'Error: Failed to connect to MetaMask\n    at Object.connect (chrome-extension://example/scripts/inpage.js:7:42)'},
    {kind: 'error', message: 'Extension failure', filename: 'chrome-extension://example/page.js'},
    {kind: 'error', message: 'Extension failure', stack: 'connect@moz-extension://example/page.js:7:42'},
    {kind: 'error', message: 'Extension failure', filename: 'safari-web-extension://example/page.js'},
  ];
  for (const error of extensionErrors) {
    assert.equal(receive({type: 'journal-page-error', version, error}), true);
    assert.deepEqual(JSON.parse(frame.dataset.error), error);
    assert.equal(frame.dataset.errorOrigin, 'extension');
    assert.equal(frame.dataset.failed, undefined);
    assert.equal(status.hidden, false);
    assert.equal(status.textContent, '正在打开互动页面…');
  }
  receive({type: 'journal-page-ready', version});
  assert.equal(status.hidden, true);
  receive({type: 'journal-page-error', version, error: extensionErrors[0]});
  assert.equal(status.hidden, true);
  assert.equal(frame.dataset.failed, undefined);
  assert.equal(log.mock.callCount(), extensionErrors.length + 1);

  // Page failures must remain visible even when followed by extension failures.
  for (const error of [
    {message: 'Failed to connect to MetaMask'},
    {filename: '/page.js', stack: extensionErrors[0].stack},
    {stack: 'Error\n    at run (/page.js:1:2)\n    at connect (chrome-extension://example/page.js:3:4)'},
    {stack: 'Error: chrome-extension://example/page.js\n    at run (/page.js:1:2)'},
  ]) {
    receive({type: 'journal-page-error', version, error});
    assert.equal(frame.dataset.errorOrigin, 'page');
    assert.equal(frame.dataset.failed, 'true');
    assert.equal(status.hidden, false);
    receive({type: 'journal-page-error', version, error: extensionErrors[0]});
    receive({type: 'journal-page-ready', version});
    assert.equal(status.hidden, false);
    assert.equal(frame.dataset.failed, 'true');
  }
});

test('attachInteractivePages hides an unready iframe on timeout so error responses are not exposed', (t) => {
  let scheduled;
  t.mock.method(globalThis, 'setTimeout', (fn) => { scheduled = fn; return 1; });
  const status = {innerHTML: ''};
  const frame = {
    isConnected: true, hidden: false, dataset: {},
    closest: () => ({querySelector: () => status}),
  };
  attachInteractivePages({querySelectorAll: () => [frame]});
  assert.equal(typeof scheduled, 'function');
  scheduled();
  assert.equal(frame.hidden, true);
  assert.match(status.innerHTML, /交互页面未能打开/);
});