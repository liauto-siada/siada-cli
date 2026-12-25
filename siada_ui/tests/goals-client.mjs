import test from 'node:test';
import assert from 'node:assert/strict';
import { createGoalsClient } from '../public/goals-client.js';
import { icon } from '../public/icons.js';

const item = {
  goal: { id: 1, lifecycle: 'active', title: 'A direction', content: 'A reason [source](#journal/42)',
    row_version: 1, created_at: '2026-01-01 08:30:00', updated_at: '2026-02-02 16:45:12' },
  todos: [
    { id: 3, parent_id: 1, progress_type: 'todo', title: 'Finished', content: 'Finished details', row_version: 3, status: 'done', position: 0, relations: [] },
    { id: 5, parent_id: 1, progress_type: 'todo', title: 'Next task', content: 'Task details', row_version: 5, status: 'todo', position: 1, relations: [] },
  ], relations: [],
};
const listing = () => ({ items: [structuredClone(item)], total: 1, categories: [], tags: [] });

function harness(t, response = listing(), initialRoute = ['goals'], options = {}) {
  const previous = { document: globalThis.document, location: globalThis.location,
    window: globalThis.window, FormData: globalThis.FormData };
  globalThis.document = { querySelector: () => null, querySelectorAll: () => [] };
  globalThis.location = { hash: '#goals/1' };
  globalThis.window = { confirm: () => true };
  globalThis.FormData = class { constructor(node) { return Object.entries(node.values); } };
  t.after(() => Object.assign(globalThis, previous));
  const requests = [], notices = [];
  let currentRoute = initialRoute;
  const client = createGoalsClient({
    confirm: async (...args) => window.confirm(...args),
    request: async (path, method, body) => {
      requests.push({ path, method, body });
      if (options.request) return options.request(path, method, body);
      return path.startsWith('/api/entries') ? { items: [] } : response;
    },
    render: () => {}, notify: (message) => notices.push(message), updateEntry: () => {},
    renderResults: options.renderResults,
    implementTodo: options.implementTodo,
    canCollaborate: options.canCollaborate,
    route: () => currentRoute,
  });
  return { client, requests, notices, navigate: (value) => { currentRoute = value; } };
}

function form(kind, values, extra = {}) {
  const error = { textContent: '', insertAdjacentHTML() {} }, submit = { disabled: false };
  const elements = Object.entries(values).map(([name, value]) => ({ name, value, defaultValue: value, tagName: 'INPUT' }));
  elements.namedItem = (name) => elements.find((input) => input.name === name);
  return { dataset: { form: `fg-${kind}`, ...extra }, values, elements, reportValidity: () => true,
    querySelector: (selector) => selector === '.fg-error' ? error : submit, error };
}

test('creating a goal closes the editor and restores focus without a previous goal', async (t) => {
  let attached = true;
  const refreshStates = [];
  const { client, requests, notices } = harness(t, listing(), ['goals'], {
    renderResults: () => refreshStates.push(attached),
  });
  await client.refresh();
  await client.click({ dataset: { action: 'fg-add-goal' } });
  let focused = false;
  document.body = document.activeElement = {};
  document.querySelector = selector => selector === '[data-action="fg-add-goal"]'
    ? { focus() { focused = true; } } : null;
  const node = form('goal-create', { title: 'Test', content: '测试目标' }, { editor: '0:goal-create:new' });
  node.closest = selector => selector === '.fg-create-goal-card' ? { remove() { attached = false; } } : null;
  await client.submit(node);
  assert.equal(node.error.textContent, '');
  assert.equal(requests.filter(r => r.method === 'POST').length, 1);
  assert.deepEqual(notices, ['已保存。']);
  assert.deepEqual(refreshStates, [false, false]);
  assert.doesNotMatch(client.view(), /data-form="fg-goal-create"/);
  assert.ok(focused);
});

test('directory plus opens the compact goal editor and cancel restores the plus', async (t) => {
  const { client } = harness(t);
  await client.refresh();
  await client.click({ dataset: { action: 'fg-add-goal' } });
  const html = client.view();
  assert.match(html, /class="fg-card-editor" aria-label="新建目标" data-form="fg-goal-create"/);
  assert.match(html, /name="title"[^>]*required maxlength="160"/);
  assert.match(html, /name="content"[^>]*maxlength="10000"/);
  assert.match(html, /data-action="fg-cancel-edit"[\s\S]*?创建目标/);
  await client.click({ dataset: { action: 'fg-cancel-edit', editor: '0:goal-create:new' } });
  assert.doesNotMatch(client.view(), /data-form="fg-goal-create"/);
  assert.match(client.view(), /data-action="fg-add-goal"/);
});

test('cards show completion counts and disclose todo text without leaving the list', async (t) => {
  const { client } = harness(t);
  await client.refresh();
  const html = client.view();
  assert.match(html, /50%/);
  assert.match(html, /1 \/ 2 已完成/);
  assert.match(html, /data-todo="3"[^>]*checked/);
  assert.match(html, /data-todo="5"/);
  assert.ok(html.indexOf('data-todo="5"') < html.indexOf('data-todo="3"'));
  assert.match(html, /data-fg-card-disclosure="todo-1-5">\s*<summary[^>]*><span>Next task<\/span><\/summary>\s*<div[^>]*>Task details/);
  assert.equal((html.match(/data-action="fg-implement-todo"/g) || []).length, 2);
  assert.match(html, /<\/details>\s*<div class="fg-card-todo-actions">[\s\S]*?data-action="fg-implement-todo"[^>]*><svg/);
  const menu = html.match(/<div id="fg-todo-menu-5"[^>]*popover[^>]*>(.*?)<\/div>/s)[1];
  assert.match(html, /popovertarget="fg-todo-menu-5"[^>]*><svg/);
  assert.deepEqual([...menu.matchAll(/data-action="([^"]+)"/g)].map(match => match[1]),
    ['fg-edit-progress', 'fg-copy-todo', 'fg-delete-progress']);
  assert.match(menu, /data-action="fg-edit-progress" data-id="5" data-goal="1"\s+aria-label="编辑：Next task"><svg[^]*?<\/svg>编辑<\/button>/);
  assert.match(menu, /data-action="fg-delete-progress" data-id="5" data-goal="1"\s+aria-label="删除：Next task"><svg[^]*?<\/svg>删除<\/button>/);
  assert.match(menu, /data-action="fg-copy-todo"[^>]*aria-label="复制：Next task"><svg[^]*?<\/svg>复制<\/button>/);
  assert.doesNotMatch(html, /展开目标|暂停目标/);
  assert.match(html, /popovertarget="fg-goal-menu-1"/);
  assert.match(html, /id="fg-goal-menu-1"[^>]*><a class="button button-secondary button-small" href="#goals\/1"><svg.*?<\/svg>打开完整目标<\/a>.*?fg-edit-description.*?fg-complete-goal.*?fg-delete-goal/s);
  assert.match(html, /<h2 id="goal-card-1:title"><a href="#goals\/1" data-card-link>A direction<\/a><\/h2>/);
  assert.match(html, /<button type="button" aria-controls="goal-card-1" title="A direction">A direction<\/button>/);
  assert.doesNotMatch(html.split('</header>').at(-1), /创建时间|最近更新 <time/);
  assert.match(html, /class="fg-card-todo-meta"><a[^>]*href="#goals\/1\/todo-5"/);
  assert.doesNotMatch(html, /milestone|里程碑|#goals\/new/);
  await client.click({ dataset: { action: 'fg-edit-progress', goal: '1', id: '5' } });
  assert.match(client.view(), /class="fg-card-editor"[^>]*data-editor="1:progress:5"[^>]*data-goal="1"/);
  assert.doesNotMatch(client.view(), /data-fg-card-disclosure="todo-1-5"/);
  await client.click({ dataset: { action: 'fg-cancel-edit', editor: '1:progress:5' } });
  assert.match(client.view(), /data-fg-card-disclosure="todo-1-5"/);
});

test('todo cards offer collaboration for unsent cloud todos and show sender or recipient', async (t) => {
  const response = listing();
  const [received, unsent] = response.items[0].todos;
  Object.assign(received, { source_type: 'shared', collaboration_status: 0, collaborator: 'sender' });
  Object.assign(unsent, { source_type: 'self_created', collaboration_status: 0 });
  let canCollaborate = false;
  const { client, requests } = harness(t, response, ['goals'], { canCollaborate: () => canCollaborate });
  await client.refresh();
  const disabled = client.view();
  assert.doesNotMatch(disabled, /fg-share-todo|fg-revoke-todo-share|fg-todo-share-status/);
  await client.click({ dataset: { action: 'fg-share-todo', id: '1', todo: '5' } });
  assert.equal(requests.length, 1);
  canCollaborate = true;
  const available = client.view();
  assert.match(available, /aria-label="发送：Next task">@<span[^>]*>发送给协作者<\/span><\/button><button[^>]*aria-label="实现：Next task"/);
  assert.ok(available.includes(`${icon('sparkle')}<span class="capture-tooltip" aria-hidden="true">用 Siada 实现</span>`));
  assert.doesNotMatch(available, /发送：Finished/);
  assert.match(available, /class="fg-todo-share-status is-received"[^>]* aria-label="来自 sender 的共享"[^>]*><svg[^]*?<\/svg><span>sender<\/span><\/span>/);

  Object.assign(unsent, { collaboration_status: 1, collaborator: 'recipient' });
  await client.refresh();
  const sent = client.view();
  assert.match(sent, /class="fg-todo-share-status"[^>]* aria-label="已发送给 recipient"[^>]*><svg[^]*?<\/svg><span>recipient<\/span><\/span>/);
  assert.match(sent, /class="icon-button fg-tip fg-revoke" data-action="fg-revoke-todo-share" data-id="1" data-todo="5" aria-label="撤回：Next task"><svg[^]*?<\/svg><span class="capture-tooltip" aria-hidden="true">撤回发送给 recipient<\/span><\/button><button[^>]*aria-label="实现：Next task"/);
  assert.doesNotMatch(sent, /aria-label="撤回：Next task">撤回<\/button>/);
  assert.doesNotMatch(sent, /撤回：Finished/);
  assert.doesNotMatch(sent, /data-action="fg-share-todo"/);
  const detail = harness(t, structuredClone(response.items[0]), ['goals', '1'], {
    canCollaborate: () => true,
  });
  await detail.client.refresh();
  assert.match(detail.client.view(), /class="icon-button fg-tip fg-revoke" data-action="fg-revoke-todo-share" data-id="1" data-todo="5" aria-label="撤回：Next task"><svg[^]*?<\/svg><span class="capture-tooltip" aria-hidden="true">撤回发送给 recipient<\/span><\/button>/);
  canCollaborate = false;
  assert.doesNotMatch(client.view(), /fg-share-todo|fg-revoke-todo-share|fg-todo-share-status/);
  await client.click({ dataset: { action: 'fg-revoke-todo-share', id: '1', todo: '5' } });
  assert.equal(requests.length, 2);
});

test('legacy todo links resolve to an expanded completed item under the goal', async (t) => {
  const { client, navigate } = harness(t, item, ['progress', '3']);
  let destination;
  location.replace = hash => { destination = hash; };
  await client.refresh();
  assert.equal(destination, '#goals/1/todo-3');
  navigate(destination.slice(1).split('/'));
  await client.refresh({ locateTodo: true });
  const html = client.view();
  assert.match(html, /A reason[\s\S]*创建于[\s\S]*待办事项/);
  assert.match(html, /"completed-1" open>[\s\S]*"inline-3" open>/);
  assert.doesNotMatch(html, /"inline-5" open/);
});

test('goal and todo sources render escaped Markdown numbering as readable text', async (t) => {
  const data = structuredClone(item);
  data.relations = data.todos[1].relations = [{ entry_id: 17, content: '1\\. First\n\n2\\. Second' }];
  const { client } = harness(t, data, ['goals', '1']);
  await client.refresh();
  const html = client.view();
  assert.equal(html.match(/1\. First/g)?.length, 2);
  assert.equal(html.match(/2\. Second/g)?.length, 2);
  assert.doesNotMatch(html, /\d\\\./);
});

test('existing evidence remains readable without creation controls', async (t) => {
  const data = structuredClone(item);
  data.todos[1].relations = [{ entry_id: 17, relation_type: 'evidence', content: 'Saved result' }];
  const { client } = harness(t, data, ['goals', '1']);
  await client.refresh();
  const html = client.view();
  assert.match(html, /Saved result[\s\S]*href="#journal\/17"/);
  assert.doesNotMatch(html, /留下一条进展证据|data-form="fg-evidence"|关联记录与进展证据/);
});

test('todo details display schedule metadata only when dates or estimates are set', async (t) => {
  const { goal, todos } = structuredClone(item);
  const progress = todos[1];
  const { client } = harness(t, { goal, todos }, ['goals', '1', 'todo-5']);
  await client.refresh();
  assert.doesNotMatch(client.view(), /fg-todo-schedule-meta/);

  progress.estimated_hours = 2;
  await client.refresh();
  assert.match(client.view(), /class="fg-todo-schedule-meta">预计 2 小时<\/small>/);

  progress.scheduled_date = '2026-12-20';
  await client.refresh();
  assert.match(client.view(), /class="fg-todo-schedule-meta">2026-12-20 · 预计 2 小时<\/small>/);
  await client.click({ dataset: { action: 'fg-edit-progress', id: '5' } });
  assert.match(client.view(), /name="title"/);
  assert.match(client.view(), /name="content"/);
  assert.doesNotMatch(client.view().match(/<form[^>]*fg-inline-progress-edit[\s\S]*?<\/form>/)[0], /name="(?:scheduled_date|estimated_hours)"/);
});

test('todo details feature the implement action and place deletion in the more menu', async (t) => {
  const { goal, todos } = structuredClone(item);
  const { client } = harness(t, { goal, todos }, ['goals', '1', 'todo-5']);
  await client.refresh();
  const html = client.view();
  assert.match(html, /data-fg-card-disclosure="inline-5" open>[\s\S]*?data-action="fg-implement-todo"/);
  assert.match(html, /popovertarget="fg-todo-menu-5"[\s\S]*?<div id="fg-todo-menu-5"[^>]*popover[^>]*><button[^>]*data-action="fg-edit-progress"[\s\S]*?data-action="fg-copy-todo"[\s\S]*?data-action="fg-delete-progress"/);
  await client.click({ dataset: { action: 'fg-edit-progress', id: '5' } });
  assert.doesNotMatch(client.view(), /data-action="fg-edit-progress" data-id="5"/);
  assert.match(client.view(), /data-form="fg-inline-progress-edit"/);
  assert.match(client.view(), /class="fg-card-editor"/);
});

test('plan and evidence sections are available from the complete goal', async (t) => {
  const response = listing();
  response.items[0].relations = [{ entry_id: 42, relation_type: 'evidence', content: 'Evidence <draft>' }];
  response.items[0].goal.detailed_plan_path = 'detailed.md';
  const { client, navigate } = harness(t, response, ['goals'], {
    request: async (path) => path === '/api/goals/1' ? response.items[0] : response,
  });
  await client.refresh();
  assert.doesNotMatch(client.view(), /Evidence &lt;draft&gt;|查看详细方案|留下.*进展证据/);
  navigate(['goals', '1']);
  await client.refresh();
  assert.match(client.view(), /Evidence &lt;draft&gt;/);
  assert.match(client.view(), /data-kind="detailed"[^>]*>查看详细方案/);
  assert.match(client.view(), /关联记录与进展证据/);
  assert.doesNotMatch(client.view(), /留下.*进展证据/);
  assert.doesNotMatch(client.view(), /暂停目标|恢复推进|fg-pause/);
});

test('goal detail keeps lifecycle actions in a refreshable group separate from tags', async (t) => {
  const response = structuredClone(item);
  const { client } = harness(t, response, ['goals', '1']);
  for (const [state, action] of [['pending', 'complete-goal'], ['active', 'complete-goal'], ['completed', 'reopen-goal']]) {
    response.goal.lifecycle = state;
    await client.refresh();
    const html = client.view();
    const group = html.match(/<div class="fg-goal-management">([\s\S]*?)<\/div>/);
    assert.ok(group);
    assert.ok(html.indexOf('data-form="fg-add-tag"') < group.index);
    assert.match(group[1], new RegExp(`data-action="fg-${action}"`));
    assert.match(group[1], /data-action="fg-delete-goal"/);
  }
});

test('complete goal plans load on demand and safely render the selected plan', async (t) => {
  const response = structuredClone(item);
  response.goal.detailed_plan_path = 'detailed.md';
  const { client, requests } = harness(t, response, ['goals', '1'], {
    request: async (path) => path.endsWith('/plans/detailed')
      ? { status: 'ready', content: '**Plan** <script>text</script> [source](#journal/42)' }
      : response,
  });
  await client.refresh();
  const output = { textContent: '', innerHTML: '' };
  globalThis.document.querySelector = (selector) => selector === '#fg-plan-content-1' ? output : null;
  await client.click({
    dataset: { action: 'fg-load-plan', kind: 'detailed' },
    closest: () => ({ querySelector: () => output }),
  });
  assert.equal(requests.at(-1).path, '/api/goals/1/plans/detailed');
  assert.match(output.innerHTML, /<strong>Plan<\/strong> &lt;script&gt;text&lt;\/script&gt; <a href="#journal\/42"/);
  assert.match(client.view(), /<strong>Plan<\/strong>/);
});

test('card writes use the selected goal and its version without navigating away', async (t) => {
  const response = listing();
  const second = { goal: { ...item.goal, id: 2, row_version: 8 }, todos: [], relations: [] };
  response.items.push(second);
  response.total = 2;
  const { client, requests } = harness(t, response);
  globalThis.location.hash = '#goals';
  await client.refresh();
  await client.click({ dataset: { action: 'fg-edit-description', goal: '2' } });
  assert.match(client.view(), /class="fg-card-editor" aria-label="编辑目标"[^>]*data-goal="2"/);
  assert.match(client.view(), /data-editor="2:description:2" data-goal="2"/);
  await client.submit(form('description-edit', { content: 'New description' }, { id: '2', goal: '2', editor: '2:description:2' }));
  await client.submit(form('inline-progress-create', { title: 'New task', content: 'Details' }, { goal: '2', parent: '2' }));
  await client.click({ dataset: { action: 'fg-complete-goal', goal: '2' } });
  await client.click({ dataset: { action: 'fg-delete-progress', goal: '1', id: '5' } });
  await client.click({ dataset: { action: 'fg-delete-goal', goal: '2' } });
  const writes = requests.filter(({ method }) => method);
  assert.deepEqual(writes.map(({ path, method }) => [method, path]), [
    ['PATCH', '/api/goals/2'], ['POST', '/api/goals/2/progress'],
    ['PATCH', '/api/goals/2'],
    ['DELETE', '/api/progress/5'], ['DELETE', '/api/goals/2'],
  ]);
  assert.deepEqual(writes[0].body, { content: 'New description', expected_row_version: 8 });
  assert.deepEqual(writes[1].body.expected_versions, [{ table: 'goals', id: 2, row_version: 8 }]);
  assert.equal(writes[1].body.position, 0);
  assert.deepEqual(writes[2].body, { lifecycle: 'completed', expected_row_version: 8 });
  assert.deepEqual(writes[3].body.expected_versions, [{ table: 'goals', id: 1, row_version: 1 }]);
  assert.equal(writes[4].body.expected_row_version, 8);
  assert.equal(globalThis.location.hash, '#goals');
});

test('a goal with exactly ten todos sorts all rows without folding', async (t) => {
  const response = listing();
  response.items[0].todos = Array.from({ length: 10 }, (_, index) => ({
    ...item.todos[0], id: index + 1, position: index,
    status: index % 2 ? 'done' : 'todo',
    created_at: `2026-01-${String(index + 1).padStart(2, '0')} 08:30:00`,
    completed_at: index % 2 ? `2026-02-${String(10 - index).padStart(2, '0')} 08:30:00` : null,
  }));
  const { client } = harness(t, response);
  await client.refresh();
  const html = client.view();
  assert.doesNotMatch(html, /fg-todo-overflow/);
  assert.deepEqual(Array.from(html.matchAll(/data-action="fg-toggle-todo"[^>]*data-todo="(\d+)"/g),
    ([, id]) => Number(id)), [9, 7, 5, 3, 1, 2, 4, 6, 8, 10]);
});

test('unfinished todos beyond the first ten are also folded', async (t) => {
  const response = listing();
  response.items[0].todos = Array.from({ length: 12 }, (_, index) => ({
    ...item.todos[1], id: index + 1, position: index,
    created_at: `2026-01-${String(index + 1).padStart(2, '0')} 08:30:00`,
  }));
  const { client } = harness(t, response);
  await client.refresh();
  const [visible, folded] = client.view().split('<details class="fg-todo-overflow"');
  const todoIds = (html) => Array.from(html.matchAll(/data-action="fg-toggle-todo"[^>]*data-todo="(\d+)"/g),
    ([, id]) => Number(id));
  assert.deepEqual(todoIds(visible), [12, 11, 10, 9, 8, 7, 6, 5, 4, 3]);
  assert.deepEqual(todoIds(folded), [2, 1]);
  assert.match(folded, /<summary>更多待办（2 项）<\/summary>/);
});

for (const detail of [false, true]) {
  test(`goal ${detail ? 'detail' : 'cards'} shows all bound tag names safely`, async (t) => {
    const tagged = structuredClone(item);
    tagged.goal.category = 'Old category';
    tagged.tags = [{ id: 1, name: 'Notebook' }, { id: 2, name: '<script>Tag</script>' }];
    const response = detail ? tagged : { ...listing(), items: [tagged] };
    const { client } = harness(t, response, detail ? ['goals', '1'] : ['goals']);
    await client.refresh();
    assert.match(client.view(), /class="fg-category">Notebook · &lt;script&gt;Tag&lt;\/script&gt;/);
    assert.doesNotMatch(client.view(), /Old category|未分类|<script>/);
    tagged.tags = [];
    await client.refresh();
    assert.doesNotMatch(client.view(), /未分类|Old category/);
  });
}

test('empty goals use a single empty state without progress counters', async (t) => {
  const response = listing();
  response.items[0].todos = [];
  const { client } = harness(t, response);
  await client.refresh();
  assert.match(client.view(), /尚未拆分待办/);
  assert.doesNotMatch(client.view(), /0%|0 \/ 0/);
  assert.doesNotMatch(client.view(), /NaN|undefined|里程碑/);
});

test('detail displays direct todo actions, descriptions and evidence links safely', async (t) => {
  const response = structuredClone(item);
  response.goal.content = '<script>alert(1)</script> [source](#journal/42) [bad](javascript:alert(1))';
  response.relations = [{ entry_id: 42, relation_type: 'evidence', content: 'Evidence <draft>' }];
  const { client } = harness(t, response, ['goals', '1']);
  await client.refresh();
  assert.match(client.view(), /待办事项|href="#progress\/5"/);
  assert.match(client.view(), /创建于 <time datetime="2026-01-01T08:30:00"/);
  assert.match(client.view(), /最近更新 <time datetime="2026-02-02T16:45:12"/);
  assert.match(client.view(), /data-fg-goal-references="1"><summary>1 条关联记录/);
  assert.match(client.view(), /Evidence &lt;draft&gt;<\/p>\s*<\/div><a[^>]*href="#journal\/42"/);
  client.captureDisclosures({
    querySelectorAll: () => [],
    querySelector: () => ({ dataset: { fgGoalReferences: '1' }, open: true }),
  });
  assert.match(client.view(), /data-fg-goal-references="1" open/);
  assert.match(client.view(), /&lt;script&gt;/);
  assert.doesNotMatch(client.view(), /<script>|href="javascript:|里程碑/);
  await client.click({ dataset: { action: 'fg-edit-progress', id: '5' } });
  await client.click({ dataset: { action: 'fg-edit-description' } });
  const html = client.view();
  assert.match(html, /data-form="fg-inline-progress-edit" data-id="5"/);
  assert.match(html, /class="fg-card-editor"/);
  assert.match(html, /data-form="fg-description-edit"/);
  assert.match(html, /class="fg-card-editor" aria-label="编辑目标"/);
  assert.doesNotMatch(html, /name="parent_id"|name="status"/);
  let depth = 0;
  for (const tag of html.match(/<\/?form\b[^>]*>/g)) {
    depth += tag.startsWith('</') ? -1 : 1;
    assert.ok(depth >= 0 && depth <= 1);
  }
  assert.equal(depth, 0);
});

test('inline edits and creates use the owning goal version and direct goal parent', async (t) => {
  const { client, requests } = harness(t, structuredClone(item), ['goals', '1']);
  await client.refresh();
  await client.submit(form('inline-progress-edit', { title: 'Updated task', content: 'Updated standard' },
    { id: '5', editor: '1:progress:5' }));
  assert.deepEqual(requests.find((r) => r.method === 'PATCH'), {
    path: '/api/progress/5', method: 'PATCH', body: {
      title: 'Updated task', content: 'Updated standard', expected_row_version: 5,
      expected_versions: [{ table: 'goals', id: 1, row_version: 1 }],
    },
  });
  await client.submit(form('inline-progress-create', { title: 'Another task', content: 'Try' },
    { parent: '1', type: 'todo', editor: '1:todo:1' }));
  const created = requests.find((r) => r.method === 'POST');
  assert.equal(created.path, '/api/goals/1/progress');
  assert.equal(created.body.parent_id, 1);
  assert.equal(created.body.progress_type, 'todo');
  assert.equal(created.body.position, 2);
  assert.deepEqual(created.body.expected_versions, [{ table: 'goals', id: 1, row_version: 1 }]);
  assert.equal(globalThis.location.hash, '#goals/1');
});

test('creation retries retain input and reuse request identity', async (t) => {
  const { client, requests } = harness(t, item, ['goals', '1'], {
    request: async (path, method) => {
      if (method === 'POST') throw new Error('Version conflict');
      return path.startsWith('/api/entries') ? { items: [] } : item;
    },
  });
  await client.refresh();
  const node = form('inline-progress-create', { title: 'New task', content: 'Try once' }, { parent: '1', type: 'todo' });
  await client.submit(node);
  await client.submit(node);
  assert.match(node.error.textContent, /输入已保留/);
  const attempts = requests.filter((r) => r.method === 'POST');
  assert.equal(attempts.length, 2);
  assert.equal(attempts[0].body.requestId, attempts[1].body.requestId);
});

test('deletion respects confirmation and sends only the goal and todo versions', async (t) => {
  const { client, requests } = harness(t, item, ['goals', '1']);
  await client.refresh();
  globalThis.window.confirm = () => false;
  await client.click({ dataset: { action: 'fg-delete-progress', id: '5' } });
  assert.equal(requests.filter((r) => r.method === 'DELETE').length, 0);
  globalThis.window.confirm = () => true;
  await client.click({ dataset: { action: 'fg-delete-progress', id: '5' } });
  assert.deepEqual(requests.find((r) => r.method === 'DELETE').body, {
    expected_row_version: 5, expected_versions: [{ table: 'goals', id: 1, row_version: 1 }],
  });
});

test('refresh retains independent drafts and cancel closes the editor without writing', async (t) => {
  const { client, requests } = harness(t, item, ['goals', '1']);
  await client.refresh();
  await client.click({ dataset: { action: 'fg-edit-description' } });
  const node = form('description-edit', { content: 'Typed draft' }, { id: '1' });
  node.elements[0].defaultValue = 'A reason';
  let captured = false;
  globalThis.document.querySelectorAll = () => {
    if (captured) node.elements[0].value = 'A reason';
    captured = true;
    return [node];
  };
  await client.refresh();
  assert.equal(node.elements[0].value, 'Typed draft');
  await client.click({ dataset: { action: 'fg-cancel-edit', editor: '1:description:1' } });
  assert.doesNotMatch(client.view(), /data-form="fg-description-edit"/);
  assert.equal(requests.filter((r) => r.method).length, 0);
});

for (const detail of [false, true]) {
  test(`completion and reopening refresh authoritative ${detail ? 'detail' : 'card'} progress`, async (t) => {
    const response = detail ? structuredClone(item) : listing();
    const { client, requests } = harness(t, response, detail ? ['goals', '1'] : ['goals'], {
      request: async (path, method, body) => {
        if (path.startsWith('/api/entries')) return { items: [] };
        if (method === 'PATCH') {
          const current = detail ? response : response.items[0];
          current.todos[1].status = body.status;
          current.todos[1].row_version++;
          current.goal.lifecycle = body.status === 'done' ? 'completed' : 'active';
          current.goal.row_version++;
        }
        return response;
      },
    });
    await client.refresh();
    assert.match(client.view().match(/<button[^>]*data-todo="3"[^>]*>/)[0], /\bdisabled\b/);
    assert.doesNotMatch(client.view().match(/<button[^>]*data-todo="5"[^>]*>/)[0], /\bdisabled\b/);
    const checkbox = { dataset: { action: 'fg-toggle-todo', id: '1', todo: '5' } };
    await client.click(checkbox);
    assert.deepEqual(requests.find((r) => r.method === 'PATCH').body, {
      status: 'done', expected_row_version: 5, expected_versions: [{ table: 'goals', id: 1, row_version: 1 }],
    });
    assert.match(client.view(), detail ? /<progress value="2" max="2"/ : /100%/);
    assert.match(client.view(), /data-todo="5"[^>]*checked/);
    assert.match(client.view().match(/<button[^>]*data-todo="5"[^>]*>/)[0], /\bdisabled\b/);
    await client.click(checkbox);
    assert.match(client.view(), detail ? /<progress value="1" max="2"/ : /50%/);
    assert.doesNotMatch(client.view().match(/<input[^>]*data-todo="5"[^>]*>/)[0], /checked|disabled/);
    assert.doesNotMatch(client.view().match(/<button[^>]*data-todo="5"[^>]*>/)[0], /\bdisabled\b/);
  });
}

test('completed groups follow the applied preference and allow individual overrides', async (t) => {
  const response = listing();
  response.items.push({ ...structuredClone(item), goal: { ...item.goal, id: 2 } });
  const { client } = harness(t, response);
  const stored = new Map();
  window.localStorage = { setItem: (key, value) => stored.set(key, value) };
  await client.refresh();
  const expanded = () => client.view().match(/data-completed="open" open/g)?.length ?? 0;
  assert.equal(expanded(), 0);
  await client.submit(form('filter', { completed_view: 'open' }));
  assert.equal(expanded(), 2);
  assert.equal(stored.get('siada.goals.completedExpanded'), 'true');
  client.openCardTodos({ dataset: { fgTodoGoal: '1', completed: 'open' }, open: false });
  assert.equal(expanded(), 1);
  await client.submit(form('filter', { completed_view: 'closed' }));
  assert.equal(expanded(), 0);
  await client.submit(form('filter', { completed_view: 'open' }));
  await client.click({ dataset: { action: 'fg-clear-filters' } });
  assert.equal(expanded(), 0);
  assert.equal(stored.get('siada.goals.completedExpanded'), 'false');
});

test('opening completed todos fetches every remaining page without opening pending overflow', async (t) => {
  const response = listing();
  Object.assign(response.items[0], { todos: [item.todos[1]], todo_total: 3, todo_done: 2, next_offset: 1 });
  const { client, requests } = harness(t, null, ['goals'], {
    request: async path => {
      if (!path.includes('/todos?')) return response;
      const offset = Number(new URL(path, 'https://example.org').searchParams.get('offset'));
      return { items: [{ ...item.todos[0], id: offset, title: `Done ${offset}` }], next_offset: offset + 1 };
    },
  });
  await client.refresh();
  assert.match(client.view(), /已完成（2）/);
  assert.equal(requests.length, 1);
  await client.openCardTodos({ dataset: { fgTodoGoal: '1', completed: 'closed' }, open: true });
  assert.equal(requests.length, 3);
  assert.match(client.view(), /Done 1.*Done 2/s);
  assert.doesNotMatch(client.view(), /<summary>更多待办|data-action="fg-more-card-todos"/);
});

test('checking and undoing move todos between groups while keeping card positions until reload', async (t) => {
  const card = { ...structuredClone(item), todo_total: 2, todo_done: 1 };
  const other = { goal: { ...item.goal, id: 2, title: 'Other goal' }, todos: [] };
  const { client, requests } = harness(t, null, ['goals'], {
    request: async (_, method, body) => {
      if (method === 'PATCH') {
        card.todos[1].status = body.status;
        card.todos[1].row_version++;
        card.goal.row_version++;
        card.goal.lifecycle = body.status === 'done' ? 'completed' : 'active';
        card.todo_done = body.status === 'done' ? 2 : 1;
        return structuredClone({ goal: card.goal, todos: [...card.todos].reverse() });
      }
      return structuredClone({ total: 2, items: card.goal.row_version === 1 ? [other, card] : [card, other] });
    },
  });
  await client.refresh();
  const checkbox = { dataset: { action: 'fg-toggle-todo', id: '1', todo: '5' } };
  for (const percent of ['100%', '50%']) {
    await client.click(checkbox);
    const html = client.view();
    assert.ok(html.includes(percent));
    assert.ok(html.indexOf('Other goal') < html.indexOf('A direction'));
    assert.equal(html.indexOf('Next task') > html.indexOf('<summary>已完成（'), percent === '100%');
    assert.ok(html.indexOf('Finished') > html.indexOf('<summary>已完成（'));
  }
  assert.equal(requests.length, 3);
  assert.equal(requests.at(-1).body.expected_row_version, 6);
  await client.click({ dataset: { action: 'fg-reload' } });
  assert.ok(client.view().indexOf('Other goal') > client.view().indexOf('A direction'));
});

test('failed saves restore the checkbox and pending saves prevent duplicates', async (t) => {
  let rejectSave;
  const response = listing();
  const { client, requests, notices } = harness(t, response, ['goals'], {
    request: async (_, method) => method === 'PATCH'
      ? new Promise((_, reject) => { rejectSave = reject; }) : response,
  });
  await client.refresh();
  const checkbox = { dataset: { action: 'fg-toggle-todo', id: '1', todo: '5' } };
  const saving = client.click(checkbox);
  assert.match(client.view(), /data-todo="5"[^>]*checked[^>]*disabled/);
  await client.click(checkbox);
  assert.equal(requests.filter((r) => r.method === 'PATCH').length, 1);
  rejectSave(new Error('Version conflict'));
  await saving;
  assert.doesNotMatch(client.view().match(/<input[^>]*data-todo="5"[^>]*>/)[0], /checked|disabled/);
  assert.match(notices[0], /未能保存.*Version conflict/);
});

test('filters reset pagination and old creation routes return to goals', async (t) => {
  const response = listing();
  response.total = 101;
  response.items[0].goal.lifecycle = 'pending';
  const { client, requests, navigate } = harness(t, response);
  await client.refresh();
  const statusFilters = [...client.view().matchAll(/data-action="fg-status" data-value="([^"]*)"/g)];
  assert.deepEqual(statusFilters.map((match) => match[1]), ['', 'pending', 'active', 'completed']);
  assert.match(client.view(), /fg-status-pending"><i><\/i>未开始/);
  await client.click({ dataset: { action: 'fg-next' } });
  assert.match(requests.at(-1).path, /offset=20&limit=20/);
  await client.submit(form('filter', { lifecycle: 'active' }));
  assert.match(requests.at(-1).path, /offset=0.*lifecycle=active/);
  for (const route of [['goals', 'new'], ['goals', 'new', '42']]) {
    navigate(route);
    const before = requests.length;
    await client.refresh();
    assert.equal(globalThis.location.hash, '#goals');
    assert.equal(requests.length, before);
  }
});

test('status filters keep the list mounted while waiting and ignore superseded results', async (t) => {
  const paints = [];
  const pending = new Map();
  const response = listing();
  const { client } = harness(t, response, ['goals'], {
    request: async (path) => {
      const lifecycle = new URL(path, 'http://localhost').searchParams.get('lifecycle');
      return lifecycle ? new Promise((resolve) => pending.set(lifecycle, resolve)) : response;
    },
    renderResults: (html, { lifecycle }) => paints.push({ html, lifecycle }),
  });
  await client.refresh();
  const select = (lifecycle) => client.submit(form('filter', { lifecycle }));
  const first = select('pending');
  const second = select('active');
  assert.deepEqual(paints, [{ html: null, lifecycle: 'pending' }, { html: null, lifecycle: 'active' }]);
  assert.match(client.view(), /id="fg-list-results"[^>]* aria-busy="true" inert/);
  assert.match(client.view(), /A direction/);
  pending.get('active')(response);
  await second;
  assert.match(paints.at(-1).html, /A direction/);
  pending.get('pending')({ items: [], total: 0, tags: [] });
  await first;
  assert.equal(paints.length, 3);
  assert.equal(paints.at(-1).lifecycle, 'active');
});

test('tag filters use identities, combine with status and reset pagination and clear', async (t) => {
  const response = listing();
  response.total = 101;
  response.tags = [{ id: 1, name: 'Shared <tag>' }, { id: 2, name: 'Shared <tag>' }];
  const { client, requests } = harness(t, response);
  await client.refresh();
  const heading = client.view().match(/<header\b[^>]*>([\s\S]*?)<\/header>/)[1];
  assert.match(heading, /popovertarget="fg-filter-panel"/);
  assert.match(heading, /id="fg-filter-panel"[^>]* popover\b[\s\S]*data-action="fg-status"[\s\S]*<details class="filter-tags">/);
  assert.match(heading, /<select hidden id="fg-tag" name="tag_id"/);
  assert.match(heading, /type="search"[^>]*aria-label="搜索标签"/);
  assert.match(heading, /data-input="goal-search"/);
  assert.match(client.view(), /value="2" >Shared &lt;tag&gt;/);
  assert.doesNotMatch(client.view(), /全部领域|name="category"/);
  await client.click({ dataset: { action: 'fg-next' } });
  await client.submit(form('filter', { tag_id: '2' }));
  assert.match(requests.at(-1).path, /offset=0.*tag_id=2/);
  assert.match(client.view(), /value="2" selected/);
  await client.submit(form('filter', { lifecycle: 'active', tag_id: '2' }));
  assert.match(requests.at(-1).path, /lifecycle=active&tag_id=2/);
  await client.click({ dataset: { action: 'fg-next' } });
  assert.match(requests.at(-1).path, /offset=20.*tag_id=2/);
  await client.submit(form('filter', { lifecycle: 'active', tag_id: '2', sort: 'created' }));
  assert.match(requests.at(-1).path, /offset=0.*lifecycle=active&tag_id=2&sort=created/);
  assert.match(client.view(), /data-value="created" data-label="最近创建" aria-pressed="true"/);
  await client.click({ dataset: { action: 'fg-next' } });
  response.items = [];
  response.total = 0;
  await client.refresh();
  assert.match(requests.at(-1).path, /offset=0.*tag_id=2/);
  assert.match(client.view(), /换一个状态或标签/);
  await client.click({ dataset: { action: 'fg-clear-filters' } });
  assert.match(requests.at(-1).path, /offset=0/);
  assert.doesNotMatch(requests.at(-1).path, /tag_id|lifecycle|category/);
});

test('goal collaboration and inclusive dates combine with tags and reset together', async (t) => {
  const { client, requests, notices } = harness(t, listing(), ['goals'], { canCollaborate: () => true });
  await client.refresh();
  assert.match(client.view(), /已发送[\s\S]*已收到[\s\S]*近7天/);
  const values = { collaboration: 'sent', updated_from: '2026-02-01', updated_to: '2026-02-07', tag_id: '4' };
  await client.submit(form('filter', values));
  const query = new URL(requests.at(-1).path, 'http://localhost').searchParams;
  for (const [key, value] of Object.entries(values)) assert.equal(query.get(key), value);
  assert.match(client.view(), /<span>3<\/span>/);
  const count = requests.length;
  await client.submit(form('filter', { ...values, updated_to: '2026-01-31' }));
  assert.equal(requests.length, count);
  assert.match(notices.at(-1), /开始日期/);
  await client.click({ dataset: { action: 'fg-clear-filters' } });
  assert.doesNotMatch(requests.at(-1).path, /collaboration|updated_from|updated_to|tag_id/);
});

test('goal details render before loading form options and plans', async (t) => {
  const { client, requests } = harness(t, item, ['goals', '1']);
  await client.refresh();
  assert.deepEqual(requests.map(({ path }) => path), ['/api/goals/1']);
  assert.match(client.view(), /A direction/);
  assert.match(client.view(), /待办事项/);
  assert.doesNotMatch(client.view(), /关联记录与进展证据/);
  assert.doesNotMatch(client.view(), /方案|fg-plan/);
});

for (const tab of ['overview', 'detailed', 'detailed-edit']) {
  test(`legacy ${tab} links replace the current URL with goal details`, async (t) => {
    const { client, requests, navigate } = harness(t, item, ['goals', '1', tab]);
    const redirects = [];
    globalThis.location.replace = (hash) => {
      redirects.push(hash);
      navigate(hash.slice(1).split('/'));
    };
    await client.refresh();
    assert.deepEqual(redirects, ['#goals/1']);
    assert.deepEqual(requests, []);
    await client.refresh();
    assert.match(client.view(), /A direction/);
  });
}

for (const detail of [false, true]) {
  test(`implementing a todo from ${detail ? 'detail' : 'cards'} opens talk with only the todo`, async (t) => {
    const submitted = [];
    const description = '  完整说明\n\n- 保留 **Markdown** 和 [来源](#journal/42)\n- <script>literal</script>  ';
    const response = detail ? structuredClone(item) : listing();
    const goalItem = detail ? response : response.items[0];
    goalItem.todos[1].content = description;
    goalItem.relations = [{ entry_id: 84, content: 'Goal source' }];
    const { client, requests, notices } = harness(t, response,
      detail ? ['goals', '1'] : ['goals'], {
        implementTodo: async (prompt) => {
          submitted.push(prompt);
          globalThis.location.hash = '#talk/implementation-1';
        },
      });
    await client.refresh();
    await client.click({ dataset: { action: 'fg-implement-todo', id: '1', todo: '3' } });
    assert.deepEqual(submitted, []);
    const button = { dataset: { action: 'fg-implement-todo', id: '1', todo: '5' } };
    await client.click(button);
    assert.deepEqual(submitted, [`实现“Next task”待办事项\n\n待办说明：\n${description.trimEnd()}`]);
    assert.doesNotMatch(client.view(), /执行中|正在提交|查看对话/);
    assert.equal(notices.length, 0);
    assert.equal(globalThis.location.hash, '#talk/implementation-1');
    assert.equal(requests.filter((request) => request.method).length, 0);
    assert.match(client.view(), /data-action="fg-implement-todo"[^>]*data-todo="5"[^>]*aria-label="实现：Next task"[^>]*><svg/);
    assert.ok(client.view().includes(`${icon('sparkle')}<span class="capture-tooltip" aria-hidden="true">用 Siada 实现</span>`));
    assert.match(client.view(), detail ? /1 \/ 2 个待办已完成/ : /50%/);
  });
}

for (const content of ['', ' \n\t ', undefined]) {
  test(`implementing a todo with ${JSON.stringify(content)} content submits only the title`, async (t) => {
    const response = listing();
    response.items[0].todos[1].content = content;
    const submitted = [];
    const { client } = harness(t, response, ['goals'], {
      implementTodo: async (prompt) => submitted.push(prompt),
    });
    await client.refresh();
    await client.click({ dataset: { action: 'fg-implement-todo', id: '1', todo: '5' } });
    assert.deepEqual(submitted, ['实现“Next task”待办事项']);
  });
}

test('todo navigation failures propagate to the caller without goal execution state', async (t) => {
  const { client, notices } = harness(t, listing(), ['goals'], {
    implementTodo: async () => {
      throw new Error('Connection unavailable');
    },
  });
  await client.refresh();
  const button = { dataset: { action: 'fg-implement-todo', id: '1', todo: '5' } };
  await assert.rejects(client.click(button), /Connection unavailable/);
  assert.equal(notices.length, 0);
  assert.doesNotMatch(client.view(), /执行中|正在提交|查看对话/);
  assert.match(client.view(), /data-action="fg-implement-todo"[^>]*data-todo="5"[^>]*aria-label="实现：Next task"[^>]*><svg/);
});