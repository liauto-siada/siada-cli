import test from 'node:test';
import assert from 'node:assert/strict';
import { createProductionClient } from '../public/production-client.js';

function harness(initialRoute = ['journal'], status = 'ready') {
  let currentRoute = initialRoute;
  const calls = [];
  const topic = { id: 1, name: 'Reading', entryCount: 1,
    entries: [{ id: 42, content: 'An original note' }],
    earliest: { id: 42, content: 'An original note' },
    latest: { id: 42, content: 'An original note' } };
  const client = createProductionClient({
    request: async (path) => {
      calls.push(path);
      if (path === '/api/topics') return { items: [topic] };
      if (path === '/api/topics/navigation') return { items: [] };
      if (path === '/api/topics/1/supplements?status_only=true') return { items: [] };
      return { topic, status,
        content: '# Reading\n\n## A stage\n\n**Progress** from [a note](#journal/42).\n\n- One\n- Two\n\n<script>alert(1)</script>' };
    },
    route: () => currentRoute, render: () => {}, notify: () => {}, updateEntry: () => {},
  });
  return { client, calls, navigate: (route) => { currentRoute = route; } };
}

test('recent topics use names as the sole entry without filter buttons or hash prefixes', async () => {
  const { client } = harness();
  await client.refresh();
  const rail = client.topicRail();
  assert.match(rail, /class="topic-rail-link" href="#topics\/1">Reading<\/a>/);
  assert.doesNotMatch(rail, /<button|查看主题|# Reading|Reading ·/);
});

test('topic links open rendered content and record sources without editing forms', async () => {
  const { client, calls } = harness(['topics', '1']);
  await client.refresh();
  const html = client.view();
  assert.ok(calls.includes('/api/topics/1/reading?view=auto&include_tags=true'));
  assert.match(html, /topic-reading-content/);
  assert.match(html, /<h3>A stage<\/h3>/);
  assert.match(html, /<strong>Progress<\/strong>/);
  assert.match(html, /href="#journal\/42"/);
  assert.match(html, /<ul>\s*<li>One<\/li>\s*<li>Two<\/li>\s*<\/ul>/);
  assert.match(html, /&lt;script&gt;/);
  assert.match(html, /data-action="fp-edit">[\s\S]*<span>编辑主题<\/span>/);
  assert.match(html, /data-action="fp-delete" data-topic-id="1"><svg[^>]*data-dsh-icon="trash-outline"[^>]*>.*?<\/svg>删除主题/);
  assert.doesNotMatch(html, /管理主题/);
  assert.doesNotMatch(html, /topics\/1\/edit/);
  assert.doesNotMatch(html, /<form|<input|<textarea|<script>/);
});

test('edit makes the title and body editable in place with a save button', async () => {
  const { client } = harness(['topics', '1']);
  await client.refresh();
  await client.click({ dataset: { action: 'fp-edit' } });
  const html = client.view();
  assert.match(html, /data-form="fp-save-content"/);
  assert.match(html, /<input name="name"/);
  assert.match(html, /<textarea[^>]*name="content"/);
  assert.match(html, /topic-editor-actions.*type="submit"/s);
  assert.match(html, /&lt;script&gt;/);
  assert.doesNotMatch(html, /<script>|管理主题/);
});

test('Feishu action dispatches the prompt for the displayed saved topic only', async () => {
  const prompts = [];
  const topic = { id: 7, name: '当前主题', entries: [] };
  const client = createProductionClient({
    route: () => ['topics', '7'], render() {}, notify() {},
    openPrompt: (...args) => prompts.push(args),
    request: async (path, method, body) => {
      if (path === '/api/topics/7/reading?view=auto&include_tags=true') return { topic, status: 'ready', content: '正文', contentHash: 'first' };
      if (path === '/api/topics/7/feishu-export-prompt') {
        assert.equal(method, 'POST');
        assert.deepEqual(body, { title: '当前主题', content: '正文' });
        return { prompt: '当前主题的任务' };
      }
      return { items: [] };
    },
  });
  await client.refresh();
  const html = client.view();
  assert.doesNotMatch(html, /topic-control-tip/);
  assert.match(html, /aria-describedby="topic-tip-supplement"[^>]*data-action="fp-supplement"[\s\S]*id="topic-tip-supplement">AI 根据补充内容自行完善主题。<\/span>/);
  assert.match(html, /aria-describedby="topic-tip-edit"[^>]*data-action="fp-edit"[\s\S]*id="topic-tip-edit">人工完善主题。<\/span>/);
  assert.match(html, /aria-describedby="topic-tip-export"[^>]*data-action="fp-export-feishu">[\s\S]*<svg[^>]*review-control-icon[\s\S]*<span>导出<\/span><\/button><span class="topic-control-tooltip" role="tooltip" id="topic-tip-export">使用 Siada 生成飞书文档<\/span>/);
  assert.match(html, /role="toolbar" focusgroup="toolbar wrap"/);
  assert.match(html, /popovertarget="topic-more-menu"[^>]*aria-expanded="false"[^>]*aria-controls="topic-more-menu"/);
  assert.match(html, /id="topic-more-menu"[^>]*popover="auto"/);
  const button = { dataset: { action: 'fp-export-feishu' } };
  await client.click(button);
  assert.deepEqual(prompts, [['将《当前主题》生成为飞书文档', '当前主题的任务']]);
});

test('regeneration uses a short request, blocks duplicate clicks and refreshes the completed page', async () => {
  const topic = { id: 1, name: 'Reading', entryCount: 0, entries: [] };
  const content = { topic, status: 'ready', content: 'Latest saved body' };
  const timers = [], calls = [], notices = [];
  let status = 'idle', posts = 0, unavailable = false;
  const client = createProductionClient({
    request: async (path, method, body) => {
      calls.push({ path, method, body });
      if (path === '/api/topics') return { items: [topic] };
      if (path === '/api/topics/navigation') return { items: [] };
      if (path === '/api/topics/1/supplements?status_only=true') return { items: [] };
      if (path.includes('/interactive-page')) {
        if (method === 'POST') { posts += 1; status = 'queued'; }
        if (unavailable) throw new Error('Connection failed');
        return { request_id: 'page-1', status };
      }
      return status === 'succeeded' ? { ...content, topic: { ...topic, has_interactive_page: true,
        interactive_page_url: `/api/interactive-pages/topic/1/${'a'.repeat(32)}/index.html` } } : content;
    },
    route: () => ['topics', '1', 'text'], render: () => {}, notify: (message) => notices.push(message),
    updateEntry: () => {}, setTimeoutImpl: (callback) => { timers.push(callback); return timers.length; },
    clearTimeoutImpl: () => {},
  });
  await client.refresh();
  await new Promise((resolve) => setImmediate(resolve));
  assert.match(client.view(), /<span>生成交互页<\/span>/);
  await client.click({ dataset: { action: 'fp-regenerate-page' } });
  await new Promise((resolve) => setImmediate(resolve));
  await client.click({ dataset: { action: 'fp-regenerate-page' } });
  assert.equal(posts, 1);
  assert.match(client.view(), /data-action="fp-regenerate-page" disabled/);
  assert.deepEqual(calls.find((call) => call.method === 'POST').body, {});
  unavailable = true;
  timers.pop()();
  await new Promise((resolve) => setImmediate(resolve));
  assert.match(client.view(), /正在尝试重新连接/);
  unavailable = false;
  status = 'succeeded';
  timers.pop()();
  await new Promise((resolve) => setImmediate(resolve));
  assert.match(client.view(), /href="#topics\/1">交互页<\/a>/);
  assert.match(client.view(), /Latest saved body/);
  assert.doesNotMatch(client.view(), /data-action="fp-regenerate-page" disabled/);
  assert.equal(notices.length, 1);
});

test('a page finished while the user was away stays visible after returning to the topic', async () => {
  const topic = { id: 1, name: 'Reading', entryCount: 0, entries: [] };
  const notices = [];
  let status = 'idle';
  let currentRoute = ['topics', '1', 'text'];
  const content = () => ({ topic: status === 'succeeded' ? { ...topic, has_interactive_page: true,
    interactive_page_url: `/api/interactive-pages/topic/1/${'a'.repeat(32)}/index.html` } : { ...topic },
    status: 'ready', content: 'Latest saved body' });
  const client = createProductionClient({
    request: async (path, method) => {
      if (path === '/api/topics') return { items: [topic] };
      if (path === '/api/topics/navigation') return { items: [] };
      if (path === '/api/topics/1/supplements?status_only=true') return { items: [] };
      if (path.includes('/interactive-page')) {
        if (method === 'POST') { status = 'queued'; return { request_id: 'page-1', status }; }
        return { status };
      }
      return content();
    },
    route: () => currentRoute, render: () => {}, notify: (message) => notices.push(message),
    updateEntry: () => {}, setTimeoutImpl: () => 1, clearTimeoutImpl: () => {},
  });
  const flush = () => new Promise((resolve) => setImmediate(resolve));
  await client.refresh();
  await flush();
  await client.click({ dataset: { action: 'fp-regenerate-page' } });
  await flush();
  assert.match(client.view(), /role="status">交互页生成中…/);
  assert.doesNotMatch(client.view(), /交互页面已生成/);

  currentRoute = ['journal'];
  await client.refresh();
  await flush();
  status = 'succeeded';

  currentRoute = ['topics', '1', 'text'];
  await client.refresh();
  await flush();
  assert.deepEqual(notices, ['交互页面已生成，点击“交互页”查看。']);
  assert.match(client.view(), /<p role="status">交互页面已生成，点击“交互页”查看。<\/p>/);
  assert.match(client.view(), /href="#topics\/1">交互页<\/a>/);

  // The result is page state rather than a notice, so it survives further renders.
  await client.refresh();
  await flush();
  assert.match(client.view(), /<p role="status">交互页面已生成，点击“交互页”查看。<\/p>/);
  assert.deepEqual(notices, ['交互页面已生成，点击“交互页”查看。']);

  // A new generation replaces the finished state with its own progress.
  await client.click({ dataset: { action: 'fp-regenerate-page' } });
  await flush();
  assert.doesNotMatch(client.view(), /交互页面已生成/);
  assert.match(client.view(), /role="status">交互页生成中…/);
});

test('supplement opens the journal-style composer without a note form and keeps its own draft', async () => {
  const { client } = harness(['topics', '1']);
  await client.refresh();
  await client.click({ dataset: { action: 'fp-supplement' } });
  client.supplementDraft('Clarify <this>');
  assert.match(client.view(), /data-form="fp-supplement"/);
  assert.match(client.view(), /notebook-writing compact-writing/);
  assert.match(client.view(), /Clarify &lt;this&gt;/);
  assert.doesNotMatch(client.view(), /data-form="capture"|记录选项|important_meaning/);
  assert.match(client.view(), /aria-expanded="true"[^>]*>[\s\S]*?<span>收起<\/span><\/button>/);
  await client.click({ dataset: { action: 'fp-supplement' } });
  assert.doesNotMatch(client.view(), /data-form="fp-supplement"/);
  assert.match(client.view(), /aria-expanded="false"[^>]*>[\s\S]*?<span>补充<\/span><\/button>/);
  await client.click({ dataset: { action: 'fp-supplement' } });
  assert.match(client.view(), /Clarify &lt;this&gt;/);
});

test('supplement submission failure preserves feedback and retry waits for text and code', async () => {
  const initial = { topic: { id: 1, name: 'Reading', updated_at: '2026-01-01',
    entries: [], entryCount: 0 }, content: 'Original', contentHash: 'a'.repeat(64), status: 'ready' };
  const saved = { ...initial, content: 'Updated' };
  const calls = [], timers = [], notices = [];
  let fail = true, pageReady = false, accepted = false;
  const client = createProductionClient({
    request: async (path, method, body) => {
      calls.push({ path, method, body });
      if (method === 'POST') {
        if (fail) throw new Error('提交失败');
        accepted = true;
        return { run_id: 'production-test', status: 'queued' };
      }
      if (path === '/api/topics/1/supplements?status_only=true') {
        return { items: accepted ? [{ run_id: 'production-test', status: pageReady ? 'succeeded' : 'updating_page' }] : [] };
      }
      if (path === '/api/topics') return { items: [initial.topic] };
      return pageReady ? saved : initial;
    },
    route: () => ['topics', '1'], render: () => {},
    notify: (message, options) => notices.push({ message, error: options?.error }),
    updateEntry: () => {}, setTimeoutImpl: (callback) => timers.push(callback),
  });
  const original = globalThis.FormData;
  globalThis.FormData = class { constructor(form) { return new Map(Object.entries(form.fields)); } };
  try {
    await client.refresh();
    await client.click({ dataset: { action: 'fp-supplement' } });
    const form = { dataset: { form: 'fp-supplement' }, fields: { content: 'Clarify' } };
    await client.submit(form);
    assert.match(client.view(), /Clarify/);
    assert.deepEqual(notices, [{ message: '提交失败', error: true }]);
    fail = false;
    await client.submit(form);
    await new Promise((resolve) => setImmediate(resolve));
    assert.match(client.view(), /正在更新交互页/);
    assert.doesNotMatch(client.view(), /data-form="fp-supplement"/);
    assert.deepEqual(calls.find((call) => call.method === 'POST').body, {
      content: 'Clarify', expected_updated_at: '2026-01-01', expected_content_hash: 'a'.repeat(64),
    });
    pageReady = true;
    timers.shift()();
    await new Promise((resolve) => setImmediate(resolve));
    assert.match(client.view(), /Updated/);
    assert.doesNotMatch(client.view(), /data-form="fp-supplement"/);
    assert.deepEqual(notices.at(-1), { message: '主题已更新。', error: false });
    assert.ok(!calls.some((call) => call.path.includes('/api/entries')));
  } finally { globalThis.FormData = original; }
});

test('queued supplements update only status and preserve a new draft when generation finishes', async () => {
  const initial = { topic: { id: 1, name: 'Reading', updated_at: '2026-01-01',
    entries: [], entryCount: 0 }, content: 'Original', contentHash: 'a'.repeat(64), status: 'ready' };
  let runs = [], timers = [], fullRenders = 0, partialRenders = 0;
  const writes = [];
  const versions = [];
  const client = createProductionClient({
    request: async (path, method, body) => {
      if (path === '/api/topics/navigation') return { items: [] };
      if (path === '/api/topics') return { items: [initial.topic] };
      if (method === 'POST') {
        writes.push(body.content);
        versions.push(body.expected_content_hash);
        const run = { run_id: `run-${writes.length}`, status: 'queued' };
        runs.push(run);
        return { ...run };
      }
      if (path === '/api/topics/1/supplements?status_only=true') return { items: structuredClone(runs) };
      if (!runs.length) return initial;
      return { ...initial, contentHash: 'b'.repeat(64), content: runs.every((run) => run.status === 'succeeded') ? 'Updated' : initial.content };
    },
    route: () => ['topics', '1'], render: () => { fullRenders++; },
    renderNavigation: () => {}, renderSupplement: () => { partialRenders++; },
    notify: () => {}, updateEntry: () => {},
    setTimeoutImpl: (callback) => { timers.push(callback); }, clearTimeoutImpl: () => {},
  });
  const original = globalThis.FormData;
  globalThis.FormData = class { constructor(form) { return new Map(Object.entries(form.fields)); } };
  const flush = () => new Promise((resolve) => setImmediate(resolve));
  try {
    await client.refresh();
    await flush();
    const before = fullRenders;
    await client.click({ dataset: { action: 'fp-supplement' } });
    await client.submit({ dataset: { form: 'fp-supplement' }, fields: { content: 'First' } });
    await flush();
    assert.doesNotMatch(client.view(), /data-form="fp-supplement"/);
    runs[0].status = 'running';
    await client.click({ dataset: { action: 'fp-supplement' } });
    await client.submit({ dataset: { form: 'fp-supplement' }, fields: { content: 'Second' } });
    await flush();
    assert.match(client.supplementStatus(), /正在更新主题/);
    assert.match(client.supplementStatus(), /1 条补充排队/);
    assert.deepEqual(writes, ['First', 'Second']);
    assert.deepEqual(versions, ['a'.repeat(64), 'b'.repeat(64)]);
    assert.equal(fullRenders, before);
    const partialBefore = partialRenders;
    timers.at(-1)();
    await flush();
    assert.equal(fullRenders, before);
    assert.equal(partialRenders, partialBefore);
    await client.click({ dataset: { action: 'fp-supplement' } });
    client.supplementDraft('Unsent third');
    runs = runs.map((run) => ({ ...run, status: 'succeeded' }));
    timers.at(-1)();
    await flush();
    assert.match(client.supplementComposer(), /Unsent third/);
    assert.equal(fullRenders, before);
    assert.doesNotMatch(client.supplementStatus(), /review-processing/);
    await client.click({ dataset: { action: 'fp-supplement' } });
    assert.equal(fullRenders, before + 1);
    assert.match(client.view(), /Updated/);
  } finally { globalThis.FormData = original; }
});

test('failed saves retain the draft and a successful retry saves title and body directly', async () => {
  const initial = { topic: { id: 1, name: 'Original', updated_at: '2026-01-01 10:00:00',
    entryCount: 0, entries: [] }, content: 'Original body', contentHash: 'a'.repeat(64), status: 'ready' };
  const requests = [];
  const notices = [];
  let fail = true;
  let renders = 0;
  const client = createProductionClient({
    request: async (path, method, body) => {
      requests.push({ path, method, body });
      if (method === 'PUT') {
        if (fail) throw new Error('保存失败');
        return { ...initial, topic: { ...initial.topic, name: body.name }, content: body.content };
      }
      if (path === '/api/topics') return { items: [initial.topic] };
      if (path === '/api/topics/1/supplements?status_only=true') return { items: [] };
      return initial;
    },
    route: () => ['topics', '1'], render: () => { renders++; },
    notify: (message) => notices.push(message), updateEntry: () => {},
  });
  const submitButton = { disabled: false, textContent: '保存' };
  const cancelButton = { disabled: false };
  const input = { disabled: false };
  const form = { dataset: { form: 'fp-save-content' },
    fields: { name: 'Edited', content: 'User body' },
    querySelector: (selector) => selector === '[type="submit"]' ? submitButton : cancelButton,
    querySelectorAll: () => [input] };
  const previous = globalThis.FormData;
  globalThis.FormData = class {
    constructor(target) { return new Map(Object.entries(target.fields)); }
  };
  try {
    await client.refresh();
    await client.click({ dataset: { action: 'fp-edit' } });
    const before = renders;
    const pendingSave = client.submit(form);
    assert.equal(cancelButton.disabled, true);
    await client.click({ dataset: { action: 'fp-cancel-edit' } });
    await pendingSave;
    assert.equal(renders, before);
    assert.match(client.view(), /data-form="fp-save-content"/);
    assert.deepEqual(form.fields, { name: 'Edited', content: 'User body' });
    assert.equal(input.disabled, false);
    assert.equal(submitButton.disabled, false);
    assert.equal(cancelButton.disabled, false);
    assert.deepEqual(notices, ['保存失败']);
    fail = false;
    await client.submit(form);
    assert.deepEqual(requests.filter((request) => request.method === 'PUT').at(-1), { path: '/api/topics/1/content', method: 'PUT',
      body: { name: 'Edited', content: 'User body', expected_name: 'Original',
        expected_updated_at: '2026-01-01 10:00:00', expected_content_hash: 'a'.repeat(64) } });
    assert.match(client.view(), /<h1>Edited<\/h1>/);
    assert.match(client.view(), /User body/);
    assert.doesNotMatch(client.view(), /<textarea/);
  } finally {
    globalThis.FormData = previous;
  }
});

test('the legacy topics route shows the notebook with management collapsed', async () => {
  const { client, calls } = harness(['topics']);
  await client.refresh();
  const html = client.view();
  assert.ok(calls.includes('/api/topics'));
  assert.match(html, /<h1>笔记本<\/h1>/);
  assert.match(html, /class="topic-title-link" href="#topics\/1" data-card-link>Reading<\/a>/);
  assert.match(html, /data-topic-preview="1"/);
  assert.match(html, /<h1>笔记本<\/h1><button type="button" class="icon-button notebook-manage-toggle"\s+data-action="fp-manage-topics" aria-expanded="false"/);
  assert.match(html, /data-managing-topics="false"/);
  assert.match(html, /data-action="fp-delete" data-topic-id="1"/);
  assert.doesNotMatch(html, /topic-management-list|<h1>管理主题<\/h1>|topic-reading-content/);
});

test('the retired edit route redirects to the notebook', async () => {
  const { client, calls } = harness(['topics', '1', 'edit']);
  const previous = globalThis.location;
  globalThis.location = { hash: '' };
  try {
    await client.refresh();
    assert.equal(location.hash, 'topics/tags');
    assert.ok(!calls.includes('/api/topics/1/content'));
  } finally {
    if (previous === undefined) delete globalThis.location;
    else globalThis.location = previous;
  }
});

test('deletion targets its row, prevents repeated requests and refreshes the empty list', async () => {
  let items = [{ id: 7, name: 'A <topic>' }];
  const calls = [];
  let confirm;
  let release;
  const pending = new Promise((resolve) => { release = resolve; });
  const client = createProductionClient({
    request: async (path, method, body) => {
      calls.push({ path, method, body });
      if (method === 'DELETE') { await pending; items = []; return {}; }
      if (path === '/api/topics/navigation') return { items: [] };
      return { items };
    },
    route: () => ['topics', 'tags'], render: () => {}, notify: () => {}, updateEntry: () => {},
    openTopicDelete: (topic, remove) => { assert.equal(topic.name, 'A <topic>'); confirm = remove; },
  });
  await client.refresh();
  assert.match(client.view(), /A &lt;topic&gt;/);
  const element = { dataset: { action: 'fp-delete', topicId: '7' }, disabled: false };
  await client.click(element);
  assert.equal(calls.filter((call) => call.method === 'DELETE').length, 0);
  const deleting = confirm();
  await client.click(element);
  await confirm();
  release();
  await deleting;
  assert.equal(calls.filter((call) => call.method === 'DELETE').length, 1);
  assert.deepEqual(calls.find((call) => call.method === 'DELETE'), { path: '/api/topics/7', method: 'DELETE', body: {} });
  assert.match(client.view(), /还没有主题/);
  assert.doesNotMatch(client.view(), /data-action="fp-delete"/);
});

test('failed deletion retains the row and allows another attempt', async () => {
  let confirm;
  let attempts = 0;
  const client = createProductionClient({
    request: async (path, method) => {
      if (method === 'DELETE') { attempts += 1; throw new Error('删除失败'); }
      if (path === '/api/topics/navigation') return { items: [] };
      return { items: [{ id: 7, name: 'Keep this topic' }] };
    },
    route: () => ['topics', 'tags'], render: () => {}, notify: () => {}, updateEntry: () => {},
    openTopicDelete: (_topic, remove) => { confirm = remove; },
  });
  await client.refresh();
  const element = { dataset: { action: 'fp-delete', topicId: '7' }, disabled: false };
  await client.click(element);
  await assert.rejects(confirm(), /删除失败/);
  assert.match(client.view(), /Keep this topic/);
  await assert.rejects(confirm(), /删除失败/);
  assert.equal(attempts, 2);
});

test('missing and corrupt topic content show readable status while retaining original records', async () => {
  for (const [status, message] of [['missing', '内容正在等待生成'], ['corrupt', '内容文件损坏']]) {
    const { client } = harness(['topics', '1'], status);
    await client.refresh();
    const html = client.view();
    assert.ok(html.includes(message));
    assert.match(html, /An original note/);
    assert.doesNotMatch(html, /<form|<textarea/);
  }
});