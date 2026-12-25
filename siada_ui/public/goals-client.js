import { confirmAction } from './dialogs.js';
import { renderMarkdown } from './markdown.js';
import { listSearchBox } from './page-controls.js';
import { icon } from './icons.js';
import { goalCardAnchor, goalDirectoryLayout } from './goal-directory.js';
import { detailBackLink } from './detail-back.js';
import { todoEditor } from './todo-editor.js';
import { bindCollaboratorPicker, sendSavedTodo } from './collaborator-picker.js';
import { calendarGrid, calendarView } from './mini-calendar.js';

function tagRow(name, value, selected) {
  const attrs = value === undefined ? '' : ` data-filter-tag="${esc(value)}" aria-pressed="${selected}"`;
  return `<button type="button" data-goal-tag="${esc(name)}"${attrs}>${icon('tag')}${esc(name)}${selected ? icon('check') : ''}</button>`;
}

/* Formal goal screens use only authoritative HTTP snapshots. */
const esc = (value = '') => String(value ?? '').replace(/[&<>"']/g,
  (char) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[char]);
const labels = { pending: '未开始', active: '进行中', completed: '已完成' };
const glyph = (name) => {
  const paths = {
    target: '<circle cx="12" cy="12" r="8"/><circle cx="12" cy="12" r="4"/><circle cx="12" cy="12" r="1"/>',
  };
  return `<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths[name]}</svg>`;
};
const goalSortLabels = { updated: '最近更新', created: '最近创建' };
const goalPeriods = { 0: '全部', 1: '今天', 7: '近7天', 30: '近30天' };
function updateDates(days) {
  if (!days) return ['', ''];
  const today = new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Shanghai' }).format(new Date());
  const start = new Date(`${today}T00:00:00Z`);
  start.setUTCDate(start.getUTCDate() - days + 1);
  return [start.toISOString().slice(0, 10), today];
}
const badge = (goal) => `<span class="fg-status fg-status-${esc(goal.lifecycle)}"><i></i>${esc(labels[goal.lifecycle] || '状态待确认')}</span>`;
const goalTime = (value) => value
  ? `<time datetime="${esc(value.replace(' ', 'T'))}">${esc(value)}</time>` : '未记录';
const plainContent = (content = '') => content.replace(/\[([^\]]+)\]\([^)]+\)/g, '$1');
// Only known internal record links become anchors; all other content stays escaped.
const goalContent = (content = '') => esc(content).replace(/\[([^\]]+)\]\(#journal\/(\d+)\)/g,
  (_, title, id) => `<a href="#journal/${id}" class="fg-source-link">${title} ↗</a>`);
const todoContent = (content) => renderMarkdown(
  content,
  (href, title, html = esc(title)) =>
    /^#journal\/\d+$/.test(href) ? `<a href="${href}" class="fg-source-link">${html} ↗</a>` : html,
  { headingOffset: 2 },
);
const progressSummary = (todos) => {
  const done = todos.filter((todo) => todo.status === 'done').length;
  return { done, percent: todos.length ? Math.round(done / todos.length * 100) : 0 };
};
const TODO_PREVIEW_LIMIT = 10;
const GOAL_PAGE_SIZE = 20;
const SEARCH_DELAY_MS = 250;
// SQLite lower() folds ASCII letters only.
const searchLower = (value) => value.replace(/[A-Z]/g, (letter) => letter.toLowerCase());
const sourceRecordId = (tab) => Number(/^from-record-([1-9]\d*)$/.exec(tab)?.[1] || 0);
const linkedTodoId = (tab) => Number(/^todo-(\d+)$/.exec(tab)?.[1]) || 0;
const isGoalDetail = (tab) => !tab || Boolean(sourceRecordId(tab) || linkedTodoId(tab));

function orderedTodos(todos) {
  // API timestamps use the same sortable local datetime format.
  const newestFirst = (timeOf) => (a, b) => timeOf(b).localeCompare(timeOf(a)) || b.id - a.id;
  const pending = todos.filter((todo) => todo.status !== 'done')
    .sort(newestFirst((todo) => todo.created_at || ''));
  const completed = todos.filter((todo) => todo.status === 'done')
    .sort(newestFirst((todo) => todo.completed_at || todo.created_at || ''));
  return [...pending, ...completed];
}

function renderTodoList(sorted, renderRows, overflowKey, overflowOpen, revealedTodoIds) {
  const overflow = sorted.slice(TODO_PREVIEW_LIMIT);
  const autoExpanded = !overflowOpen && overflow.some((todo) => revealedTodoIds?.has(todo.id));
  return renderRows(sorted.slice(0, TODO_PREVIEW_LIMIT))
    + (overflow.length ? `<details class="fg-todo-overflow" data-fg-todo-overflow="${overflowKey}" ${autoExpanded ? 'open data-fg-auto-expanded' : overflowOpen ? 'open' : ''}>
      <summary>更多待办（${overflow.length} 项）</summary>${renderRows(overflow)}</details>` : '');
}

const todoChecked = (todo, saving) => saving?.todoId === todo.id ? saving.done : todo.status === 'done';
const todoPrompt = (todo) => {
  const prompt = `实现“${todo.title}”待办事项`;
  return todo.content?.trim() ? `${prompt}\n\n待办说明：\n${todo.content.trimEnd()}` : prompt;
};
const todoCheckbox = (goalId, todo, saving) =>
  `<input type="checkbox" data-action="fg-toggle-todo" data-id="${goalId}" data-todo="${todo.id}" aria-label="${esc(todo.title)}" ${todoChecked(todo, saving) ? 'checked' : ''} ${saving ? 'disabled' : ''}/>`;
const goalTags = (tags = []) =>
  `<span class="fg-category">${tags.map((tag) => esc(tag.name)).join(' · ')}</span>`;
const link = (hash, text, glyph) => `<a class="text-button" href="#${hash}">${glyph ? icon(glyph) : ''}${esc(text)}</a>`;
const goalActionIcons = {
  'add-goal': 'plus', 'cancel-edit': 'close-outline', 'complete-goal': 'check',
  'delete-goal': 'trash-outline', 'edit-description': 'edit-outline', 'clear-filters': 'close-outline',
  'reopen-goal': 'play-outline', next: 'chevron-right-outline', previous: 'chevron-left-outline', reload: 'refresh-outline',
};
const button = (action, text, attrs = '', variant = 'secondary', glyph = goalActionIcons[action]) =>
  `<button type="button" class="button button-${variant} button-small" data-action="fg-${action}" ${attrs}>${icon(glyph)}${esc(text)}</button>`;
const goalManagement = (goal, attrs) => (goal.lifecycle === 'completed'
  ? button('reopen-goal', '重新开启', attrs)
  : button('complete-goal', '完成目标', attrs))
  + button('delete-goal', '删除目标', attrs);
const version = (table, row) => ({ table, id: row.id, row_version: row.row_version });
const references = (relations = []) => relations.length
  ? `<div class="source-list">${relations.map((r) => `<div class="card"><small>${r.relation_type === 'evidence' ? '进展证据' : '起点与来源'}</small><div class="original-text journal-markdown">${renderMarkdown(r.content || '', (_url, text, label) => label ?? esc(text), { journal: true, headingOffset: 2 })}</div>${link(`journal/${r.entry_id}`, '查看完整原文')}</div>`).join('')}</div>`
  : '<p class="quiet-empty">还没有来源或进展证据。</p>';
const actionsMenu = (id, label, actions, compact = false) => `
  <button type="button" class="${compact ? 'icon-button' : 'button button-secondary button-small'} fg-more-actions" popovertarget="${id}" aria-label="${esc(label)}" title="更多操作">${compact ? icon('ellipsis-outline') : '⋯'}</button>
  <div id="${id}" class="fg-card-menu" popover role="group" aria-label="${esc(label)}">${actions}</div>`;
const goalTimes = (goal) => `<div class="fg-card-times"><span>创建于 ${goalTime(goal.created_at)}</span><span class="fg-goal-updated">最近更新 ${goalTime(goal.updated_at)}</span></div>`;

export function createGoalsClient({
  confirm = confirmAction,
  request, render, renderResults, notify, route, updateEntry, implementTodo,
  canCollaborate = () => false,
  progressLoaded = () => false,
  replaceRoute = (hash) => location.replace(hash),
  copyText = (text) => navigator.clipboard.writeText(text),
}) {
  let snapshot = null;
  let loadedRoute = '';
  let error = '';
  let generation = 0;
  let offset = 0;
  let lifecycle = '';
  let tagId = '';
  let collaboration = '', updatedFrom = '', updatedTo = '';
  const hasTodoFilter = () => Boolean(collaboration || updatedFrom || updatedTo);
  const filterCount = () => [lifecycle, tagId, collaboration, updatedFrom || updatedTo, sort !== 'updated'].filter(Boolean).length;
  function addTodoFilters(query) {
    if (collaboration) query.set('collaboration', collaboration);
    if (updatedFrom) query.set('updated_from', updatedFrom);
    if (updatedTo) query.set('updated_to', updatedTo);
  }
  let sort = 'updated';
  let search = '';
  let searchInput = '';
  let searchTimer;
  let listPending = false;
  const drafts = new Map();
  const pending = new Map();
  const editors = new Set();
  let mutating = false;
  const savingGoals = new Map();
  const openTodoOverflow = new Set();
  const completedOverrides = new Map();
  const completedKey = 'siada.goals.completedExpanded';
  let expandCompleted = false;
  try {
    expandCompleted = window.localStorage?.getItem(completedKey) === 'true';
  } catch {
    // Storage may be unavailable in restricted browser contexts.
  }
  function applyCompletedView(expanded) {
    expandCompleted = expanded;
    completedOverrides.clear();
    try {
      window.localStorage?.setItem(completedKey, String(expanded));
    } catch {
      notify('已应用待办展示设置，但无法保存到本机。');
    }
  }
  const expandedGoalReferences = new Set();
  const openCardDisclosures = new Set();
  const openedPlans = new Map();
  let todoHighlightDismissed = false;

  function dismissTodoHighlight(target) {
    if (todoHighlightDismissed || !target.closest) return;
    const [page, , tab] = route();
    if (page !== 'goals' || !(sourceRecordId(tab) || linkedTodoId(tab))) return;
    if (target.closest('.fg-todo-related')
        && !target.closest('a[href], button, input, select, textarea, label, summary, [data-action]')) return;
    const highlighted = document.querySelectorAll('.fg-todo-related');
    if (!highlighted.length) return;
    todoHighlightDismissed = true;
    for (const row of highlighted) {
      row.classList.remove('fg-todo-related');
      row.removeAttribute('tabindex');
    }
  }

  function captureDisclosures(root) {
    for (const details of root.querySelectorAll('details[data-fg-card-disclosure]')) {
      const key = details.dataset.fgCardDisclosure;
      if (details.open) openCardDisclosures.add(key);
      else openCardDisclosures.delete(key);
    }
    for (const details of root.querySelectorAll('details[data-fg-todo-overflow]:not([data-fg-auto-expanded])')) {
      const key = details.dataset.fgTodoOverflow;
      if (details.open) openTodoOverflow.add(key);
      else openTodoOverflow.delete(key);
    }
    const references = root.querySelector('[data-fg-goal-references]');
    if (!references) return;
    const goalId = Number(references.dataset.fgGoalReferences);
    if (references.open) expandedGoalReferences.add(goalId);
    else expandedGoalReferences.delete(goalId);
  }
  function todoShareStatus(todo) {
    if (!canCollaborate()) return '';
    const received = todo.source_type === 'shared';
    if (!received && todo.collaboration_status !== 1) return '';
    const collaborator = esc(todo.collaborator);
    const label = received ? `来自 ${collaborator} 的共享` : `已发送给 ${collaborator}`;
    return `<span class="fg-todo-share-status${received ? ' is-received' : ''}" role="img" aria-label="${label}" title="${label}">${icon('upRight')}<span>${collaborator}</span></span>`;
  }

  function todoActionButtons(goalId, todo, variant = 'secondary', isEditing = false, compact = false) {
    const target = `data-id="${goalId}" data-todo="${todo.id}"`;
    const title = esc(todo.title);
    let share = '';
    if (canCollaborate() && todo.source_type === 'self_created') {
      if (todo.collaboration_status === 0) {
        share = compact
          ? `<button type="button" class="icon-button fg-send fg-tip" data-action="fg-share-todo" ${target} aria-label="发送：${title}">@<span class="capture-tooltip" aria-hidden="true">发送给协作者</span></button>`
          : button('share-todo', '发送', `${target} aria-label="发送：${title}"`);
      } else if (todo.collaboration_status === 1) {
        const confirmText = todo.collaborator ? `撤回发送给 ${esc(todo.collaborator)}` : '撤回发送';
        share = compact
          ? `<button type="button" class="icon-button fg-tip fg-revoke" data-action="fg-revoke-todo-share" ${target} aria-label="撤回：${title}">${icon('reset')}<span class="capture-tooltip" aria-hidden="true">${confirmText}</span></button>`
          : button('revoke-todo-share', '撤回', `${target} aria-label="撤回：${title}"`);
      }
    }
    const row = `data-id="${todo.id}" ${goalAttr(goalId)}`;
    const edit = isEditing ? '' : button('edit-progress', '编辑', `${row} aria-label="编辑：${title}"`, 'secondary', compact && 'edit-outline');
    const copy = button('copy-todo', '复制', `${target} aria-label="复制：${title}"`, 'secondary', compact && 'copy-outline');
    const remove = button('delete-progress', '删除', `${row} aria-label="删除：${title}"`, 'secondary', compact && 'trash-outline');
    const menu = actionsMenu(`fg-todo-menu-${todo.id}`, `更多待办操作：${todo.title}`,
      edit + (compact ? copy + remove : remove + copy), compact);
    const attrs = `${target} aria-label="实现：${title}" ${todoChecked(todo, savingGoals.get(goalId)) ? 'disabled' : ''}`;
    const implement = compact
      ? `<button type="button" class="icon-button fg-tip" data-action="fg-implement-todo" ${attrs}>${icon('sparkle')}<span class="capture-tooltip" aria-hidden="true">用 Siada 实现</span></button>`
      : button('implement-todo', '实现', attrs, variant);
    return `<div class="fg-implementation">${share}${implement}${menu}</div>`;
  }

  function openTodoCollaboration(todo, currentRoute) {
    const dialog = document.createElement('dialog');
    dialog.setAttribute('aria-labelledby', 'fg-share-todo-title');
    dialog.className = 'paper-dialog';
    dialog.innerHTML = `<div class="dialog-header"><h2 id="fg-share-todo-title">发起待办协作</h2>
      <button type="button" class="icon-button" title="关闭" aria-label="关闭">${icon('close')}</button></div>
      <form class="dialog-body form-stack">
        <p>${esc(todo.title)}</p>
        <label for="fg-directory">发送给</label>
        <input id="fg-directory" data-directory maxlength="65" autocomplete="off" placeholder="搜索姓名或域账号" autofocus>
        <p role="alert" hidden></p>
        <div class="dialog-actions"><button type="button" class="button button-secondary">取消</button>
          <button type="submit" class="button button-primary">发送</button></div>
      </form>`;
    const form = dialog.querySelector('form');
    const submit = form.querySelector('[type=submit]');
    const cancel = form.querySelector('[type=button]');
    const close = dialog.querySelector('.icon-button');
    close.addEventListener('click', () => dialog.close());
    bindCollaboratorPicker(form, request, true);
    const error = form.querySelector('[role=alert]');
    dialog.addEventListener('close', () => dialog.remove(), { once: true });
    dialog.addEventListener('cancel', (event) => { if (submit.disabled) event.preventDefault(); });
    cancel.addEventListener('click', () => dialog.close());
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (submit.disabled) return;
      const account = form.elements.namedItem('target_user_id');
      close.disabled = submit.disabled = cancel.disabled = account.disabled = mutating = true;
      error.hidden = true;
      try {
        await request(`/api/progress/${todo.id}/collaboration`, 'POST', { target_user_id: account.value });
      } catch (failure) {
        error.textContent = failure.message;
        error.hidden = false;
        return;
      } finally {
        close.disabled = submit.disabled = cancel.disabled = account.disabled = mutating = false;
      }
      dialog.close();
      notify('待办已发送。');
      if (key() === currentRoute) await refresh({ resultsOnly: currentRoute === 'goals' });
    });
    document.body.append(dialog);
    dialog.showModal();
  }
  const key = () => route().join('/');
  const owns = () => ['goals', 'progress'].includes(route()[0]);
  const header = (title, href = '#goals', label = '所有目标') =>
    `${detailBackLink(href, label)}<header class="page-header"><h1>${esc(title)}</h1></header>`;
  const form = (kind, body, extra, backHref = '') =>
    `<form class="form-stack card" data-form="fg-${kind}" ${extra}>${body}<p class="fg-error" role="alert"></p><div class="dialog-actions">${backHref ? detailBackLink(backHref, '返回记录', icon('chevron-left-outline'), 'text-button') : ''}<button class="button button-primary" type="submit">${icon('save-outline')}保存</button></div></form>`;
  const goalItem = (goalId) => key() === 'goals'
    ? snapshot?.items?.find(({ goal }) => goal.id === Number(goalId))
    : goalId == null || snapshot?.goal?.id === Number(goalId) ? snapshot : null;
  const parents = (item) => [version('goals', item.goal)];
  const allVersions = () => snapshot?.goal
    ? [version('goals', snapshot.goal)]
    : snapshot?.items?.map((item) => version('goals', item.goal)) || [];
  const detailPage = () => route()[0] === 'goals' && snapshot?.goal && isGoalDetail(route()[2]);
  const draftKey = (node) => `${detailPage() ? `goals/${snapshot.goal.id}` : key()}:${node.dataset.goal || node.dataset.kind || ''}:${node.dataset.form}:${node.dataset.id || node.dataset.parent || ''}`;
  const editorKey = (kind, id, goalId = snapshot.goal.id) => `${goalId}:${kind}:${id}`;
  const editing = (kind, id, goalId) => editors.has(editorKey(kind, id, goalId));
  const goalAttr = (goalId) => goalId ? `data-goal="${goalId}"` : '';
  const progressEditor = (row, goalId, parentId) => {
    const key = editorKey(row ? 'progress' : 'todo', row?.id ?? parentId, goalId);
    const parent = row ? '' : `data-parent="${parentId}" data-type="todo"`;
    return todoEditor(row,
      `data-form="fg-inline-progress-${row ? 'edit' : 'create'}" data-id="${row?.id ?? ''}" data-editor="${key}" ${parent} ${goalAttr(goalId)}
       ${canCollaborate() && (!row || (row.source_type === 'self_created' && row.collaboration_status === 0)) ? 'data-pick-user' : ''}`,
      button('cancel-edit', '取消', `data-editor="${key}"`));
  };
  const goalEditor = (goal, goalId) => {
    const key = goal ? editorKey('description', goal.id, goalId) : '0:goal-create:new';
    return `
    <form class="fg-card-editor" aria-label="${goal ? '编辑目标' : '新建目标'}" data-form="fg-${goal ? 'description-edit' : 'goal-create'}" data-id="${goal?.id ?? ''}" data-editor="${key}" ${goalAttr(goalId)}>
      <input name="title" aria-label="目标标题" placeholder="目标标题" required maxlength="160" value="${esc(goal?.title)}">
      <textarea name="content" aria-label="目标说明（选填）" placeholder="写下原因、期望结果或当前卡点…" rows="3" maxlength="10000">\n${esc(goal?.content)}</textarea>
      <p class="fg-error" role="alert"></p>
      <div class="fg-card-editor-actions">
        ${button('cancel-edit', '取消', `data-editor="${key}"`)}
        <button class="button button-primary button-small" type="submit">${goal ? '保存修改' : '创建目标'} ${icon('check')}</button>
      </div>
    </form>`;
  };
  const findProgress = (id, item = snapshot) => item?.todos?.find((todo) => todo.id === Number(id));

  function captureEditDrafts() {
    if (loadedRoute !== key() || (!detailPage() && key() !== 'goals' && route()[0] !== 'progress')) return;
    document.querySelectorAll('[data-form^="fg-"]').forEach((node) => {
      if (node.dataset.busy || node.dataset.form === 'fg-filter') return;
      const dirtyNames = new Set(Array.from(node.elements).filter((input) => input.name && (
        input.type === 'checkbox' ? input.checked !== input.defaultChecked
          : input.tagName === 'SELECT' ? input.value !== Array.from(input.options).find((option) => option.defaultSelected)?.value
          : input.value !== input.defaultValue
      )).map((input) => input.name));
      if (dirtyNames.size) drafts.set(draftKey(node), Object.fromEntries(
        Array.from(new FormData(node)).filter(([name]) => dirtyNames.has(name))));
      else drafts.delete(draftKey(node));
    });
  }

  async function readAllGoals() {
    const items = [];
    let pageOffset = 0;
    let listing;
    do {
      listing = await request(`/api/goals?limit=200&offset=${pageOffset}`);
      items.push(...listing.items);
      pageOffset += listing.items.length;
    } while (pageOffset < listing.total && listing.items.length);
    return { ...listing, items };
  }

  function setSearch(value) {
    if (key() !== 'goals' || value === searchInput) return;
    searchInput = value;
    clearTimeout(searchTimer);
    if (searchInput.trim() !== search || loadedRoute !== 'goals') {
      searchTimer = setTimeout(() => {
        if (key() === 'goals') void refresh({ resultsOnly: true });
      }, SEARCH_DELAY_MS);
    }
  }

  async function readCardTodos(item, term, isCurrent, restoreCount = null) {
    const target = Math.min(item.todo_total, restoreCount ?? item.todo_total);
    while (item.next_offset != null && item.todos.length < target && isCurrent()) {
      const query = new URLSearchParams({
        offset: item.next_offset, version: item.goal.row_version,
      });
      if (restoreCount !== null) query.set('limit', Math.min(50, target - item.todos.length));
      if (term) query.set('search', term);
      addTodoFilters(query);
      const version = item.goal.row_version;
      const { items, next_offset: nextOffset } = await request(`/api/goals/${item.goal.id}/todos?${query}`);
      if (!isCurrent() || version !== item.goal.row_version) return;
      item.todos.push(...items);
      item.next_offset = nextOffset != null && nextOffset < item.todo_total ? nextOffset : null;
      if (restoreCount === null) return;
    }
  }

  async function loadCardTodos(item, all = false) {
    if (!item || item.todosLoading || item.next_offset == null) return;
    const ticket = generation;
    const isCurrent = () => ticket === generation && key() === 'goals' && goalItem(item.goal.id) === item;
    const selector = `details.${all ? 'fg-completed' : 'fg-todo-overflow'}[data-fg-todo-goal="${item.goal.id}"]`;
    const hadFocus = document.activeElement?.closest?.(selector);
    const paint = () => {
      captureEditDrafts();
      render();
      restoreDraft();
    };
    item.todosLoading = true;
    item.todosError = '';
    paint();
    try {
      await readCardTodos(item, search, isCurrent, all ? item.todo_total : null);
    } catch (failure) {
      item.todosError = failure.message;
      item.todosStale = failure.code === 'version_conflict';
    } finally {
      item.todosLoading = false;
      if (isCurrent()) {
        paint();
        if (hadFocus && document.activeElement === document.body) {
          document.querySelector(`${selector}[open] > summary`)?.focus({ preventScroll: true });
        }
      }
    }
  }

  function openCardTodos(details) {
    if (key() !== 'goals' || loadedRoute !== key() || listPending) return;
    if (details.dataset.completed !== undefined) {
      const id = details.dataset.fgTodoGoal;
      if (details.open !== (details.dataset.completed === 'open')) {
        completedOverrides.set(id, details.open);
        details.dataset.completed = details.open ? 'open' : 'closed';
      }
      const card = goalItem(id);
      if (details.open && card && !card.todosError) return loadCardTodos(card, true);
      return;
    }
    const overflowKey = `card-${details.dataset.fgTodoGoal}`;
    if (!details.open) {
      openTodoOverflow.delete(overflowKey);
      return;
    }
    openTodoOverflow.add(overflowKey);
    const item = goalItem(details.dataset.fgTodoGoal);
    if (item && item.todos.length === item.todoPreviewCount && !item.todosError) return loadCardTodos(item);
  }

  async function refresh({ resultsOnly = false, locateTodo = false, announceSort = false } = {}) {
    if (!owns()) return;
    if (locateTodo) todoHighlightDismissed = false;
    captureEditDrafts();
    const current = key();
    const listing = current === 'goals';
    let previousCards = null;
    if (listing) {
      clearTimeout(searchTimer);
      const term = searchInput.trim();
      if (search !== term) {
        offset = 0;
        completedOverrides.clear();
      }
      else if (resultsOnly && loadedRoute === current) {
        previousCards = new Map(snapshot?.items?.map((item) => [item.goal.id, item]));
      }
      search = term;
    }
    const ticket = ++generation;
    const isCurrent = () => ticket === generation && current === key()
      && (!listing || search === searchInput.trim());
    const updateList = listing && resultsOnly && renderResults;
    const paint = updateList ? () => renderResults(listPending ? null : goalListResults(), {
      lifecycle, tagId, sort, activeCount: filterCount(), searchInput, tags: snapshot?.tags || [],
      sortSummary: announceSort && !listPending && !error
        ? `已按${goalSortLabels[sort]}排序，共 ${snapshot.total} 个目标。` : '',
    }) : render;
    listPending = Boolean(listing && resultsOnly);
    if (!listPending || loadedRoute !== current) {
      loadedRoute = '';
      snapshot = null;
    }
    error = '';
    paint();
    try {
      const [page, id, tab] = route();
      let result;
      if (page === 'progress') {
        result = await request(`/api/progress/${id}`);
      }
      else if (id === 'link') {
        result = { ...await readAllGoals(), entry: await request(`/api/entries/${tab}`) };
      } else if (id === 'new') {
        location.hash = '#goals';
        return;
      } else if (id) {
        if (!isGoalDetail(tab)) {
          replaceRoute(`#goals/${id}`);
          return;
        }
        result = await request(`/api/goals/${id}`);
      } else {
        const query = new URLSearchParams({ offset, limit: GOAL_PAGE_SIZE, view: 'cards' });
        if (lifecycle) query.set('lifecycle', lifecycle);
        if (tagId) query.set('tag_id', tagId);
        addTodoFilters(query);
        if (search) query.set('search', search);
        if (sort !== 'updated') query.set('sort', sort);
        result = await request(`/api/goals?${query}`);
        if (!isCurrent()) return;
        if (offset > 0 && !result.items.length) {
          offset = 0;
          query.set('offset', offset);
          result = await request(`/api/goals?${query}`);
        }
        const todoFilterKey = JSON.stringify([collaboration, updatedFrom, updatedTo, search]);
        for (const item of result.items) {
          item.todoPreviewCount = item.todos.length;
          item.todoFilterKey = todoFilterKey;
        }
        if (isCurrent() && previousCards) {
          await Promise.all(result.items.map(async (item) => {
            const previous = previousCards.get(item.goal.id);
            if (item.todo_total === undefined || !previous || previous.todoFilterKey !== todoFilterKey
                || previous.todos.length <= previous.todoPreviewCount
                || !openTodoOverflow.has(`card-${item.goal.id}`)) return;
            if (previous.goal.row_version === item.goal.row_version) {
              item.todos = [...previous.todos];
              item.next_offset = previous.next_offset;
            } else {
              try {
                await readCardTodos(item, search, isCurrent, previous.todos.length);
              } catch (failure) {
                item.todosError = failure.message;
                item.todosStale = failure.code === 'version_conflict';
              }
            }
          }));
        }
      }
      if (!isCurrent()) return;
      if (page === 'progress') {
        progressLoaded(id);
        replaceRoute(`#goals/${result.goal.id}/todo-${Number(id)}`);
        return;
      }
      const targetId = linkedTodoId(tab);
      if (targetId && (locateTodo || loadedRoute !== current)) {
        openCardDisclosures.add(`inline-${targetId}`);
        if (findProgress(targetId, result)?.status === 'done') openCardDisclosures.add(`completed-${id}`);
      }
      snapshot = result;
      loadedRoute = current;
      listPending = false;
      paint();
      restoreDraft();
      if (locateTodo && page === 'goals' && (sourceRecordId(tab) || targetId)) {
        const todo = document.querySelector('.fg-todo.fg-todo-related');
        todo?.focus({ preventScroll: true });
        todo?.scrollIntoView({ block: 'start', behavior: 'instant' });
      }
    } catch (failure) {
      if (!isCurrent()) return;
      if (route()[0] === 'progress' && progressLoaded(route()[1], failure)) return;
      error = failure.message;
      loadedRoute = current;
      listPending = false;
      paint();
    }
  }

  function restoreDraft() {
    for (const node of document.querySelectorAll('[data-form^="fg-"]')) {
      if (node.hasAttribute?.('data-pick-user')) bindCollaboratorPicker(node, request);
      const saved = drafts.get(draftKey(node));
      if (!saved) continue;
      for (const [name, value] of Object.entries(saved)) {
        const input = node.elements.namedItem(name);
        if (input) {
          if (input.type === 'checkbox') input.checked = value === 'on';
          else input.value = value;
          if (name === 'target_user_id') input.dispatchEvent(new Event('change'));
        }
      }
    }
  }

  const tagOptions = (current) => {
    const bound = new Set((current.tags || []).map((tag) => tag.id));
    return (current.allTags || []).filter((tag) => !bound.has(tag.id))
      .map((tag) => tagRow(tag.name)).join('');
  };

  async function openOptions(details) {
    const kind = details.dataset.fgOptions;
    if (!details.open || !snapshot?.goal || loadedRoute !== key()) return;
    const current = snapshot;
    const ticket = generation;
    const field = 'allTags';
    if (current[field] || current[`${field}Request`]) return;
    const status = details.querySelector('[data-fg-options-status]');
    const reading = request('/api/journal/tags');
    current[`${field}Request`] = reading;
    status.textContent = '正在读取候选项…';
    try {
      const result = await reading;
      if (current !== snapshot || ticket !== generation || loadedRoute !== key()) return;
      current[field] = result.items;
      for (const live of document.querySelectorAll(`details[data-fg-options="${kind}"]`)) {
        live.querySelector('.goal-tag-options').innerHTML = tagOptions(current);
        filterGoalTags(live.querySelector('[name="tag_name"]'));
        live.querySelector('[data-fg-options-status]').textContent = '';
      }
    } catch {
      if (details.isConnected && current === snapshot && ticket === generation) {
        status.textContent = '候选项读取失败，重新展开可重试。';
      }
    } finally {
      delete current[`${field}Request`];
    }
  }


  function todoDetail(row, goal) {
    const relations = row.relations || [];
    const sources = relations.filter((relation) => relation.relation_type !== 'evidence');
    const evidence = relations.filter((relation) => relation.relation_type === 'evidence');
    return `<section class="fg-inline-body" aria-label="待办详情">
      <div class="fg-todo-markdown">${row.content?.trim() ? todoContent(row.content) : '<p class="quiet-empty">暂无详情。</p>'}</div>
      ${todoActionButtons(goal.id, row, 'secondary', false, true)}
      <section class="fg-evidence-section fg-todo-context" aria-label="来源与历史记录">
        ${sources.length ? `<details ${cardDisclosure(`progress-${row.id}-sources`)}><summary>来源（${sources.length}）</summary>${references(sources)}</details>` : ''}
        <details ${cardDisclosure(`progress-${row.id}-history`)}><summary>历史记录${evidence.length ? `（${evidence.length} 条进展证据）` : ''}</summary>
          <ul class="fg-todo-times">
            <li>创建于 ${goalTime(row.created_at)}</li><li>最近更新 ${goalTime(row.updated_at)}</li>
            ${row.completed_at ? `<li>完成于 ${goalTime(row.completed_at)}</li>` : ''}
          </ul>
          ${evidence.length ? references(evidence) : ''}
        </details>
      </section>
    </section>`;
  }

  const cardDisclosure = (key, forceOpen = false) =>
    `data-fg-card-disclosure="${key}"${forceOpen || openCardDisclosures.has(key) ? ' open' : ''}`;
  const todoSchedule = (todo, className = '') => {
    const parts = [];
    if (todo.scheduled_date) parts.push(esc(todo.scheduled_date));
    if (todo.estimated_hours != null) parts.push(`预计 ${esc(todo.estimated_hours)} 小时`);
    return parts.length ? `<small${className ? ` class="${className}"` : ''}>${parts.join(' · ')}</small>` : '';
  };
  const todoLink = (todo, goalId) => `<a class="text-button" href="#goals/${goalId}/todo-${todo.id}" aria-label="待办详情：${esc(todo.title)}">待办详情</a>`;
  const planControls = (goal) => {
    const kinds = [['overview', '查看方案概览'], ['detailed', '查看详细方案']]
      .filter(([kind]) => goal[`${kind}_plan_path`]);
    const opened = openedPlans.get(goal.id);
    const content = opened && opened.version === goal.row_version ? opened.html : '';
    return kinds.length ? `<section class="fg-plan-section"><h3>推进方案</h3>
      <div class="fg-plan-actions">${kinds.map(([kind, label]) => button('load-plan', label,
        `data-kind="${kind}"`)).join('')}</div>
      <div id="fg-plan-content-${goal.id}" class="fg-todo-markdown" aria-live="polite">${content}</div></section>` : '';
  };

  function directionCard(item, searchTerm) {
    const { goal, todos, tags = [], todo_total: total = todos.length } = item;
    const goalId = goal.id;
    const attrs = goalAttr(goalId);
    const saving = savingGoals.get(goalId);
    const anchor = goalCardAnchor(goalId);
    const editingDescription = editing('description', goalId, goalId);
    const done = item.todo_done ?? progressSummary(todos).done;
    const percent = total ? Math.round(done / total * 100) : 0;
    const matchedTodoIds = new Set(searchTerm
      ? todos.filter((todo) => searchLower(todo.title).includes(searchTerm)).map((todo) => todo.id)
      : []);
    const renderRows = (rows) => `<ul>${rows.map((todo) => {
      const editingTodo = editing('progress', todo.id, goalId);
      if (editingTodo) {
        return `<li class="fg-card-edit-row">${progressEditor(todo, goalId)}</li>`;
      }
      return `
      <li class="fg-card-todo-row ${todoChecked(todo, saving) ? 'is-done' : ''}${matchedTodoIds.has(todo.id) ? ' fg-todo-match' : ''}">
        ${todoCheckbox(goalId, todo, saving)}
        <details class="fg-card-todo-details" ${cardDisclosure(`todo-${goalId}-${todo.id}`, editingTodo)}>
          <summary class="fg-todo-title"><span>${esc(todo.title)}</span>${todoShareStatus(todo)}</summary>
          <div class="fg-card-todo-body">${esc(todo.content) || '这个待办还没有填写内容。'}</div>
          <div class="fg-card-todo-meta">${todoSchedule(todo)}${todoLink(todo, goalId)}</div>
        </details>
        <div class="fg-card-todo-actions">${todoActionButtons(goalId, todo, 'secondary', editingTodo, true)}</div>
      </li>`;
    }).join('')}</ul>`;
    const overflowKey = `card-${goalId}`;
    const overflowOpen = openTodoOverflow.has(overflowKey);
    const sorted = item.todo_total === undefined ? item.displayTodos ?? orderedTodos(todos) : todos;
    const pending = sorted.filter(todo => todo.status !== 'done');
    const completed = sorted.filter(todo => todo.status === 'done');
    const completedOpen = completedOverrides.get(String(goalId))
      ?? (expandCompleted || completed.some(todo => matchedTodoIds.has(todo.id)));
    const previewCount = Math.min(item.todoPreviewCount ?? TODO_PREVIEW_LIMIT, total - done);
    const remaining = total - done - previewCount;
    const paging = item.todosLoading ? '<p role="status">正在读取待办…</p>'
      : `${item.todosError ? `<p role="alert">${esc(item.todosError)}</p>` : ''}
         ${item.todosStale ? button('reload', '重新加载待办', attrs)
           : item.next_offset != null ? button('more-card-todos', item.todosError ? '重试' : '加载更多待办', attrs) : ''}`;
    const todoRows = item.todo_total === undefined
      ? renderTodoList(pending, renderRows, overflowKey, overflowOpen, matchedTodoIds)
      : renderRows(pending.slice(0, previewCount)) + (remaining > 0
        ? `<details class="fg-todo-overflow" data-fg-todo-overflow="${overflowKey}" data-fg-todo-goal="${goalId}" ${overflowOpen ? 'open' : ''}>
          <summary>更多待办（${remaining} 项）</summary>
          ${renderRows(pending.slice(previewCount))}
          ${pending.length < total - done ? paging : ''}
        </details>` : '');
    return `<article class="fg-direction-card" id="${anchor}" tabindex="-1" aria-labelledby="${anchor}:title">
      <div class="fg-card-meta">${goalTags(tags)}<div class="fg-card-actions">${badge(goal)}
        ${actionsMenu(`fg-goal-menu-${goalId}`, `目标操作：${goal.title}`,
          `<a class="button button-secondary button-small" href="#goals/${goalId}">${icon('arrow')}打开完整目标</a>`
          + button('edit-description', '编辑说明', attrs) + goalManagement(goal, attrs), true)}
      </div></div>
      <h2 id="${anchor}:title"${editingDescription ? ' hidden' : ''}><a href="#goals/${goalId}" data-card-link>${esc(goal.title)}</a></h2>
      ${editingDescription ? goalEditor(goal, goalId)
        : goal.content ? `<p class="fg-card-description">${esc(plainContent(goal.content))}</p>` : ''}
      ${total ? `<div class="fg-card-todos" id="fg-todos-${goalId}" aria-label="${esc(goal.title)}的待办事项">
          <div class="fg-card-todo-progress" title="${percent}%"><strong>待办事项</strong><span>${done} / ${total} 已完成${saving ? ' · 正在保存…' : ''}</span></div>
          ${todoRows}
          ${done ? `<details class="fg-completed" data-fg-todo-goal="${goalId}" data-completed="${completedOpen ? 'open' : 'closed'}" ${completedOpen ? 'open' : ''}>
            <summary>已完成（${done}）</summary>${renderRows(completed)}
            ${completed.length < done ? paging : ''}</details>` : ''}</div>`
        : '<p class="quiet-empty fg-no-todos">尚未拆分待办</p>'}
      <div class="fg-card-add-todo">
        ${editing('todo', goalId, goalId) ? progressEditor(null, goalId, goalId)
          : button('add-progress', '＋ 添加待办', `data-type="todo" data-parent="${goalId}" ${attrs}`)}
      </div>
    </article>`;
  }

  function goalList() {
    const statusFilters = ['', ...Object.keys(labels)];
    const tags = loadedRoute === 'goals' ? snapshot?.tags || [] : [];
    const activeCount = filterCount();
    return `<section class="fg-page">
      <header class="page-heading fg-heading fg-list-heading">
        <div class="fg-list-title"><h1>目标</h1></div>
        <div class="fg-list-controls">
          ${editors.has('0:goal-create:new') ? '' : button('add-goal', '新建目标')}
          <div class="journal-type-controls">
            <button type="button" class="journal-type" popovertarget="fg-filter-panel" aria-label="筛选目标" title="筛选目标">${icon('filter')}${activeCount ? `<span>${activeCount}</span>` : ''}</button>
            <div id="fg-filter-panel" class="journal-type-menu fg-filter-panel" popover role="group" aria-label="目标筛选">
              <div class="filter-title"><strong>筛选目标</strong><button type="button" class="text-button" data-action="fg-clear-filters">重置</button></div>
              <div class="filter-caption">目标状态</div>
              <div class="fg-filters" role="group" aria-label="目标状态">${statusFilters.map((value) => {
                const label = labels[value] || '全部';
                return `<button type="button" data-action="fg-status" data-value="${value}" data-label="${label}" aria-pressed="${value === lifecycle}" class="${value === lifecycle ? 'active' : ''}">${label}</button>`;
              }).join('')}</div>
              <form id="fg-filter-form" data-form="fg-filter">
                <input type="hidden" name="lifecycle" value="${esc(lifecycle)}">
                <input type="hidden" name="sort" value="${esc(sort)}">
                <div class="fg-sort-options"><span>已完成待办</span>
                  <div class="fg-filters" role="radiogroup" aria-label="已完成待办">
                    <label><input type="radio" name="completed_view" value="open" ${expandCompleted ? 'checked' : ''}>全部展开</label>
                    <label><input type="radio" name="completed_view" value="closed" ${expandCompleted ? '' : 'checked'}>全部收起</label>
                  </div>
                </div>
                ${canCollaborate() ? `<div class="fg-sort-options"><span>协作</span>
                  <div class="fg-filters" role="radiogroup" aria-label="协作">
                    ${Object.entries({ '': '全部', sent: '已发送', received: '已收到' }).map(([value, label]) =>
                      `<label><input type="radio" name="collaboration" value="${value}" ${collaboration === value ? 'checked' : ''}>${label}</label>`).join('')}
                  </div></div>` : ''}
                <div class="fg-sort-options"><span>待办更新</span>
                  <div class="fg-filters" role="group" aria-label="待办更新">
                    ${Object.entries(goalPeriods).map(([days, label]) => {
                      const [from, to] = updateDates(Number(days));
                      const active = from === updatedFrom && to === updatedTo;
                      return `<button type="button" data-action="fg-period" data-days="${days}" aria-pressed="${active}" class="${active ? 'active' : ''}">${label}</button>`;
                    }).join('')}
                  </div>
                </div>
                <div class="fg-date-range">
                  ${['updated_from', 'updated_to'].map((name, i) => {
                    const label = i ? '结束日期' : '开始日期';
                    const value = i ? updatedTo : updatedFrom;
                    return `<button type="button" data-action="fg-date" data-field="${name}" aria-expanded="false" aria-controls="goal-calendar">${icon('calendar')}<span>${esc(value || label)}</span></button>`;
                  }).join('<span>至</span>')}
                </div>
                <div id="goal-calendar" hidden>
                  <input type="hidden" name="updated_from" value="${esc(updatedFrom)}">
                  <input type="hidden" name="updated_to" value="${esc(updatedTo)}">
                  <div class="filter-calendar"></div>
                  <button type="button" class="text-button" data-action="fg-date-clear">清除此日期</button>
                </div>
                <details class="filter-tags">
                  <summary>${icon('tag')}<span>${esc(tags.find(tag => String(tag.id) === tagId)?.name || '全部标签')}</span>${icon('down')}</summary>
                  <label class="sr-only" for="fg-tag">标签</label>
                  <select hidden id="fg-tag" name="tag_id" data-applied-tag="${esc(tagId)}"><option value="">全部标签</option>${tags.map((tag) => `<option value="${esc(tag.id)}" ${String(tag.id) === tagId ? 'selected' : ''}>${esc(tag.name)}</option>`).join('')}</select>
                  <input type="search" autocomplete="off" placeholder="搜索标签…" aria-label="搜索标签">
                  <div class="goal-tag-options"></div>
                  <div class="filter-caption" hidden>没有匹配的标签</div>
                </details>
              </form>
              <div class="fg-sort-options" role="group" aria-label="排序方式">
                <span>排序</span>
                <div class="fg-filters">${Object.entries(goalSortLabels).map(([value, label]) =>
                  `<button type="button" data-action="fg-sort" data-value="${value}" data-label="${label}" aria-pressed="${value === sort}" class="${value === sort ? 'active' : ''}">${label}</button>`).join('')}</div>
              </div>
              <div class="fg-sort-options fg-filter-actions">
                <button type="submit" form="fg-filter-form" class="button button-small button-primary">筛选</button>
              </div>
            </div>
          </div>
          ${listSearchBox('goal-search', '搜索目标或待办名称', searchInput)}
        </div>
      </header>
      ${editors.has('0:goal-create:new') ? `<section class="fg-create-goal-card">${goalEditor()}</section>` : ''}
      <p id="fg-sort-status" class="sr-only" role="status"></p>
      <div id="fg-list-results" role="region" aria-label="目标列表" tabindex="-1" ${listPending ? 'aria-busy="true" inert' : ''}>${goalListResults()}</div>
    </section>`;
  }

  function goalListResults() {
    if (loadedRoute !== 'goals') return '<p role="status">正在读取目标…</p>';
    if (error) return `<p role="alert">${esc(error)}</p>${button('reload', '重新加载')}`;
    const filtered = search || lifecycle || tagId || hasTodoFilter();
    const searchTerm = searchLower(search);
    return `${snapshot.items.length ? goalDirectoryLayout(snapshot.items.map(({ goal }) => goal),
        `<div class="fg-direction-grid">${snapshot.items.map((item) =>
          directionCard(item, searchTerm)).join('')}</div>`, snapshot.total) : `<div class="fg-empty"><span>${glyph('target')}</span><h2>${filtered ? '这里暂时没有符合条件的目标' : '从一件在意的事开始'}</h2><p>${search ? '换一个关键词，或调整状态和标签。' : filtered ? '换一个状态或标签，看看其他目标。' : '在随手记中留下想法，或点击上方「新建目标」直接开始。'}</p>${filtered ? button('clear-filters', '查看全部目标') : `<a class="button button-primary" href="#journal">${icon('edit-outline')}记一下</a>`}</div>`}
      ${snapshot.total > GOAL_PAGE_SIZE ? `<nav class="fg-pagination" aria-label="目标列表分页">${button('previous', '上一页', offset === 0 ? 'disabled' : '')}<span>${offset + 1}–${offset + snapshot.items.length} / ${snapshot.total} 个目标</span>${button('next', '下一页', offset + GOAL_PAGE_SIZE >= snapshot.total ? 'disabled' : '')}</nav>` : ''}`;
  }

  function view() {
    if (key() === 'goals') return goalList();
    if (loadedRoute !== key()) return `${header('目标')}<p role="status">正在读取目标…</p>`;
    if (error) return `${header('目标')}<p role="alert">${esc(error)}</p>${button('reload', '重新加载')}`;
    const [page, id, tab] = route();
    if (id === 'link') {
      const current = snapshot.entry.goal;
      return header('关联已有目标', `#journal/${tab}`, '返回记录') + form('link',
        `<p>当前目标：${esc(current?.title || '未关联')}。更换或解除会清理旧目标的来源和证据。</p>
        <label>关联目标<select name="goal_id"><option value="">不关联目标</option>${snapshot.items.map(({ goal }) =>
          `<option value="${goal.id}" ${goal.id === current?.id ? 'selected' : ''}>${esc(goal.title)} · ${labels[goal.lifecycle]}</option>`).join('')}</select></label>`,
        '', `#journal/${tab}`);
    }
    const goal = snapshot.goal;
    const todos = snapshot.todos;
    const { done } = progressSummary(todos);
    const saving = savingGoals.get(goal.id);
    const recordId = sourceRecordId(tab);
    const relatedTodoIds = new Set(recordId ? todos
      .filter((todo) => todo.relations.some((relation) => relation.entry_id === recordId))
      .map((todo) => todo.id) : []);
    if (linkedTodoId(tab)) relatedTodoIds.add(linkedTodoId(tab));
    const renderRows = (rows) => rows.map((todo) => {
      const highlighted = !todoHighlightDismissed && relatedTodoIds.has(todo.id);
      if (editing('progress', todo.id)) return `<div class="fg-card-edit-row">${progressEditor(todo)}</div>`;
      return `<div class="fg-todo ${todoChecked(todo, saving) ? 'is-done' : ''}${highlighted ? ' fg-todo-related' : ''}"${highlighted ? ' tabindex="-1"' : ''}>${todoCheckbox(goal.id, todo, saving)}
        <details class="fg-inline-task" ${cardDisclosure(`inline-${todo.id}`)}>
          <summary><strong>${esc(todo.title)}</strong>${todoShareStatus(todo)}${todoSchedule(todo, 'fg-todo-schedule-meta')}${icon('chevron-right-outline')}</summary>
          ${todoDetail(todo, goal)}
        </details>
      </div>`;
    }).join('');
    const sorted = orderedTodos(todos);
    const completed = sorted.filter((todo) => todo.status === 'done');
    const active = sorted.filter((todo) => todo.status !== 'done');
    const editingDescription = editing('description', goal.id);
    const relations = snapshot.relations || [];
    return `<section class="fg-page fg-detail fg-goal-detail">
      <div class="fg-goal-toolbar detail-page-toolbar">
        ${detailBackLink('#goals', '所有目标', icon('chevron-left-outline'))}
        <div class="fg-goal-toolbar-actions">
          <button type="button" class="icon-button" popovertarget="goal-detail-management" aria-label="目标管理" title="目标管理">${icon('ellipsis-outline')}</button>
          <div id="goal-detail-management" popover aria-label="目标管理">
          <details data-fg-options="tags"><summary>
            ${icon('tag', 'tag-entry')}${icon('chevron-left-outline', 'tag-back')}管理标签${icon('chevron-right-outline', 'tag-next')}
          </summary><div class="fg-tag-manager" aria-label="管理目标标签">
            ${(snapshot.tags || []).map((tag) => `<span class="fg-tag-pill">${esc(tag.name)}<button type="button" class="text-button" data-action="fg-unlink-tag" data-tag-id="${tag.id}" aria-label="移除标签：${esc(tag.name)}">×</button></span>`).join('')}
            <form data-form="fg-add-tag" class="fg-tag-add-form">
              <input name="tag_name" maxlength="100" autocomplete="off" placeholder="搜索或添加标签…" aria-label="添加目标标签">
              <button type="submit" class="icon-button" aria-label="添加标签">${icon('plus')}</button>
              <span role="status" data-fg-options-status></span>
              <div class="goal-tag-options">${tagOptions(snapshot)}</div>
            </form>
          </div></details>
          <div class="fg-goal-management">${goalManagement(goal)}</div>
          </div>
        </div>
      </div>
      <article class="fg-goal-sheet" aria-labelledby="fg-goal-title">
        <header class="fg-intro">
          <div class="fg-card-meta"><h1 id="fg-goal-title" tabindex="-1">${esc(goal.title)}</h1>${badge(goal)}${snapshot.tags?.length ? goalTags(snapshot.tags) : ''}</div>
          ${editingDescription ? goalEditor(goal) : `<div class="fg-intro-text">
            <div class="fg-full-description">${goal.content?.trim() ? goalContent(goal.content) : '<span class="quiet-empty">添加目标说明</span>'}</div>
            <button class="icon-button" type="button" data-action="fg-edit-description" title="编辑说明" aria-label="编辑说明">${icon('edit-outline')}</button>
          </div>`}
          ${goalTimes(goal)}
        </header>
        <section class="fg-path-section">
          <div class="fg-section-heading"><h2>待办事项</h2><button class="icon-button" type="button" data-action="fg-add-progress" data-type="todo" data-parent="${goal.id}" title="添加待办事项" aria-label="添加待办事项">${icon('plus')}</button></div>
          ${todos.length ? `<div class="fg-detail-progress">
            <p id="fg-goal-progress-label">${done} / ${todos.length} 个待办已完成</p>
            <progress value="${done}" max="${todos.length}" aria-labelledby="fg-goal-progress-label"></progress>
          </div>` : ''}
          ${saving ? '<p class="fg-todo-saving" role="status">正在保存…</p>' : ''}
          ${editing('todo', goal.id) ? progressEditor(null, undefined, goal.id) : ''}
          <div class="fg-todos">${renderRows(active)}
            ${completed.length ? `<details class="fg-completed" ${cardDisclosure(`completed-${goal.id}`, Boolean(recordId && completed.some(todo => relatedTodoIds.has(todo.id))))}>
              <summary>已完成（${completed.length}）</summary>${renderRows(completed)}</details>` : ''}
            ${todos.length ? '' : '<p class="quiet-empty">还没有待办事项。</p>'}
          </div>
        </section>
        ${planControls(goal)}
        ${relations.length ? `<section class="fg-evidence-section">
          <h2>关联记录与进展证据</h2>
          <details class="fg-goal-references" data-fg-goal-references="${goal.id}"${expandedGoalReferences.has(goal.id) ? ' open' : ''}><summary>${relations.length} 条关联记录</summary>${references(relations)}</details>
        </section>` : ''}
      </article>
    </section>`;
  }

  async function click(element) {
    const action = element.dataset.action.slice(3);
    if (action === 'date' || action.startsWith('date-')) return pickFilterDate(element, action);
    if (action === 'period') {
      closeCalendar(element.form);
      const fields = element.form.elements;
      const [from, to] = updateDates(Number(element.dataset.days));
      fields.updated_from.value = from;
      fields.updated_to.value = to;
      fields.updated_from.dispatchEvent(new Event('input', { bubbles: true }));
      return;
    }
    if (action === 'reload') return refresh({ resultsOnly: key() === 'goals', locateTodo: !snapshot && !todoHighlightDismissed });
    if ((action === 'status' || action === 'sort') && key() === 'goals') {
      const form = element.closest('#fg-filter-panel').querySelector('#fg-filter-form');
      form.elements.namedItem(action === 'status' ? 'lifecycle' : 'sort').value = element.dataset.value;
      for (const option of element.closest('.fg-filters').querySelectorAll('button')) {
        option.classList.toggle('active', option === element);
        option.setAttribute('aria-pressed', String(option === element));
      }
      return;
    }
    if (!snapshot || loadedRoute !== key() || listPending) return;
    const isList = key() === 'goals';
    const item = goalItem(element.dataset.goal);
    const goal = item?.goal;
    const currentRoute = key();
    if (action === 'more-card-todos' && isList) return loadCardTodos(item, Boolean(element.closest?.('.fg-completed')));
    if (action === 'load-plan') {
      const kind = element.dataset.kind;
      if (!detailPage() || !goal || !['overview', 'detailed'].includes(kind)) return;
      const section = element.closest('.fg-plan-section');
      const output = section.querySelector('.fg-todo-markdown');
      const opening = { version: goal.row_version, html: '' };
      openedPlans.set(goal.id, opening);
      output.textContent = '正在读取方案…';
      try {
        const plan = await request(`/api/goals/${goal.id}/plans/${kind}`);
        opening.html = plan.status === 'ready' && plan.content
          ? todoContent(plan.content) : esc(plan.message || '方案尚未生成。');
      } catch (failure) {
        opening.html = esc(`方案未能读取：${failure.message}`);
      }
      if (openedPlans.get(goal.id) === opening && goalItem(goal.id)?.goal.row_version === opening.version) {
        const currentOutput = document.querySelector(`#fg-plan-content-${goal.id}`);
        if (currentOutput) currentOutput.innerHTML = opening.html;
      }
      return;
    }
    if (action === 'previous' || action === 'next') {
      const nextOffset = offset + (action === 'next' ? GOAL_PAGE_SIZE : -GOAL_PAGE_SIZE);
      if (nextOffset < 0 || nextOffset >= snapshot.total) return;
      offset = nextOffset;
      const loadingPage = refresh({ resultsOnly: true });
      const pageTicket = generation;
      await loadingPage;
      if (pageTicket === generation && key() === 'goals' && !listPending) {
        const results = document.querySelector('#fg-list-results');
        results?.focus({ preventScroll: true });
        results?.scrollIntoView({ block: 'start' });
      }
      return;
    }
    if (action !== 'copy-todo' && (mutating || savingGoals.size)) return;
    captureEditDrafts();
    const hadFocus = document.activeElement === element;
    const menu = element.closest?.('.fg-card-menu');
    const menuTrigger = menu && `[popovertarget="${menu.id}"]`;
    if (menu) {
      menu.hidePopover();
      document.querySelector(menuTrigger)?.focus({ preventScroll: true });
    }
    if (action === 'share-todo' || action === 'revoke-todo-share') {
      if (!canCollaborate()) return;
      const todo = findProgress(element.dataset.todo, goalItem(element.dataset.id));
      if (todo?.source_type !== 'self_created') return;
      if (action === 'share-todo' && todo.collaboration_status === 0) {
        openTodoCollaboration(todo, currentRoute);
      } else if (action === 'revoke-todo-share' && todo.collaboration_status === 1) {
        element.disabled = mutating = true;
        try {
          await request(`/api/progress/${todo.id}/collaboration`, 'DELETE', {
            expected_row_version: todo.row_version,
          });
          notify('已撤回待办。');
        } catch (failure) {
          notify(failure.message, { error: true });
          if (failure.code !== 'collaboration_version_conflict' && failure.code !== 'journal_commit_unknown') return;
        } finally {
          element.disabled = mutating = false;
        }
        if (key() === currentRoute) {
          await refresh({ resultsOnly: currentRoute === 'goals' });
          if (hadFocus && key() === currentRoute) {
            document.querySelector(`[data-action="fg-share-todo"][data-todo="${todo.id}"], [data-action="fg-revoke-todo-share"][data-todo="${todo.id}"]`)?.focus({ preventScroll: true });
          }
        }
      }
      return;
    }
    if (action === 'implement-todo' || action === 'copy-todo') {
      const goalId = Number(element.dataset.id);
      const todo = findProgress(element.dataset.todo, goalItem(goalId));
      if (!todo) return;
      const prompt = todoPrompt(todo);
      if (action === 'copy-todo') {
        try {
          await copyText(prompt);
          notify('已复制待办。');
        } catch {
          notify('未能复制待办，请重试。', { error: true });
        }
        return;
      }
      if (todo.status === 'done') return;
      if (!implementTodo) throw new Error('当前服务无法实现待办事项。');
      await implementTodo(prompt, { todoId: todo.id, todoTitle: todo.title, goalId, hash: `#progress/${todo.id}` });
      return;
    }
    if (action === 'add-goal' && key() === 'goals') {
      editors.add('0:goal-create:new');
      render();
      restoreDraft();
      document.querySelector('form[data-editor="0:goal-create:new"] input')?.focus();
      return;
    }
    if (action === 'unlink-tag' && goal) {
      const targetTagId = Number(element.dataset.tagId);
      if (!targetTagId) return;
      mutating = true;
      element.disabled = true;
      try {
        await request('/api/journal/tag-relations', 'DELETE', {
          tag_id: targetTagId, application_type: 'goal', application_id: goal.id,
        });
        notify('已移除标签。');
        await refresh();
      } catch (failure) { notify(failure.message, { error: true }); }
      finally { mutating = false; element.disabled = false; }
      return;
    }
    if (['edit-progress', 'edit-description', 'add-progress', 'cancel-edit'].includes(action)) {
      let editor;
      if (action === 'cancel-edit') {
        editor = element.dataset.editor;
        document.querySelectorAll('[data-form][data-editor]').forEach((node) => {
          if (node.dataset.editor === editor) {
            drafts.delete(draftKey(node));
            pending.delete(draftKey(node));
          }
        });
        editors.delete(editor);
      } else {
        if (!goal) return;
        const row = action === 'edit-progress' ? findProgress(element.dataset.id, item) : null;
        if (action === 'edit-progress' && !row) return;
        editor = action === 'edit-progress' ? editorKey('progress', row.id, goal.id)
          : action === 'edit-description' ? editorKey('description', goal.id, goal.id)
          : editorKey(element.dataset.type, Number(element.dataset.parent), goal.id);
        editors.add(editor);
      }
      render();
      restoreDraft();
      if (action !== 'cancel-edit') document.querySelector(`form[data-editor="${editor}"] input, form[data-editor="${editor}"] textarea`)?.focus();
      else if (isList) {
        const [goalId, kind, id] = editor.split(':');
        const selector = kind === 'todo' ? `[data-action="fg-add-progress"][data-goal="${goalId}"]`
          : kind === 'progress' ? `[popovertarget="fg-todo-menu-${id}"]`
            : `[popovertarget="fg-goal-menu-${goalId}"]`;
        document.querySelector(selector)?.focus({ preventScroll: true });
      }
      return;
    }
    if (action === 'toggle-todo') {
      const goalId = Number(element.dataset.id);
      const item = goalItem(goalId);
      const todo = findProgress(element.dataset.todo, item);
      if (!todo || savingGoals.has(goalId)) return;
      const done = todo.status !== 'done';
      savingGoals.set(goalId, { todoId: todo.id, done });
      render();
      restoreDraft();
      try {
        const updated = await request(`/api/progress/${todo.id}`, 'PATCH', {
          status: done ? 'done' : 'todo', expected_row_version: todo.row_version,
          expected_versions: [version('goals', item.goal)],
        });
        if (done && updated?.goal?.lifecycle === 'completed' && item.goal.lifecycle !== 'completed') {
          notify(lifecycle && lifecycle !== 'completed' ? '目标已自动完成，可在「已完成」筛选中查看。' : '待办已全部完成，目标已完成。');
        }
        if (isList && !hasTodoFilter() && key() === currentRoute && goalItem(goalId) === item
            && updated?.goal?.id === goalId && Array.isArray(updated.todos)) {
          // Preserve relative order within each group. Status changes invalidate the old offset.
          const previous = item.todo_total === undefined ? item.displayTodos ?? orderedTodos(item.todos) : item.todos;
          const remaining = new Map(updated.todos.map(row => [row.id, row]));
          const rows = [];
          for (const row of previous) {
            if (remaining.has(row.id)) rows.push({ ...row, ...remaining.get(row.id) });
            remaining.delete(row.id);
          }
          rows.push(...orderedTodos([...remaining.values()]));
          item.goal = { ...item.goal, ...updated.goal };
          item.todos = rows;
          if (item.todo_total === undefined) {
            item.displayTodos = rows;
          } else {
            item.todo_total = rows.length;
            item.todo_done = progressSummary(rows).done;
            item.next_offset = null;
            item.todosError = '';
          }
        } else if (key() === currentRoute) {
          await refresh({ resultsOnly: isList });
        }
      } catch (failure) {
        notify(`待办未能保存：${failure.message}。请刷新后重试。`);
      } finally {
        savingGoals.delete(goalId);
        if (key() === currentRoute) {
          render();
          restoreDraft();
          const checkbox = document.querySelector(`[data-action="fg-toggle-todo"][data-id="${goalId}"][data-todo="${todo.id}"]`);
          const closedOverflow = checkbox?.closest(':is(.fg-todo-overflow, .fg-completed):not([open])');
          (closedOverflow?.querySelector('summary') || checkbox)?.focus({ preventScroll: true });
        }
      }
      return;
    }
    if (action === 'clear-filters') {
      applyCompletedView(false);
      lifecycle = tagId = searchInput = '';
      collaboration = updatedFrom = updatedTo = '';
      sort = 'updated';
      offset = 0;
      return refresh();
    }
    element.disabled = true;
    mutating = true;
    try {
      if (action === 'complete-goal' || action === 'reopen-goal') {
        if (!goal) return;
        const nextLifecycle = action === 'complete-goal' ? 'completed' : 'active';
        const { goal: saved } = await request(`/api/goals/${goal.id}`, 'PATCH', {
          lifecycle: nextLifecycle, expected_row_version: goal.row_version,
        });
        const statusNotice = action === 'complete-goal' ? '目标已完成。' : '目标已重新开启。';
        if (key() === 'goals') {
          await refresh({ resultsOnly: true });
          notify(statusNotice);
          return;
        }
        if (route()[0] === 'goals' && Number(route()[1]) === saved.id && isGoalDetail(route()[2])) {
          if (!snapshot) return await refresh();
          if (loadedRoute === key() && snapshot.goal?.id === saved.id && snapshot.goal.row_version <= saved.row_version) {
            snapshot.goal = saved;
            const detail = document.querySelector('.fg-detail');
            if (detail) {
              detail.querySelector('.fg-status').outerHTML = badge(saved);
              detail.querySelector('.fg-goal-updated').innerHTML = `最近更新 ${goalTime(saved.updated_at)}`;
              const management = detail.querySelector('.fg-goal-management');
              const focusedAction = management.contains(document.activeElement) ? document.activeElement.dataset.action
                : hadFocus && element.isConnected && document.activeElement === document.body ? element.dataset.action : '';
              management.innerHTML = goalManagement(saved);
              if (focusedAction) {
                const target = management.querySelector(`[data-action="${focusedAction}"]`) || detail.querySelector('h1');
                target.focus({ preventScroll: true });
              }
            }
          }
        }
        notify(statusNotice);
        return;
      }
      if (action.startsWith('delete-')) {
        const deletingGoal = action === 'delete-goal';
        const row = deletingGoal ? goal : findProgress(element.dataset.id, item);
        if (!row || !await confirm(deletingGoal ? '删除目标及全部待办？' : '删除这条待办？',
          `「${row.title}」将被删除。关联记录仍会保留。`) || key() !== currentRoute) return;
        await request(`/api/${deletingGoal ? 'goals' : 'progress'}/${row.id}`, 'DELETE', {
          expected_row_version: row.row_version,
          expected_versions: deletingGoal ? [] : parents(item),
        });
        if (key() !== currentRoute) return;
        if (isList || (!deletingGoal && detailPage())) {
          if (!deletingGoal) editors.delete(editorKey('progress', row.id, goal.id));
          if (isList) return await refresh({ resultsOnly: true });
          await refresh();
        }
        else location.hash = deletingGoal ? '#goals' : `#goals/${goal.id}`;
        return;
      }
      await refresh();
    } catch (failure) { notify(`${failure.message} 请重新加载后再提交。`); }
    finally {
      element.disabled = false;
      mutating = false;
      if (hadFocus && element.isConnected && document.activeElement === document.body) {
        element.focus({ preventScroll: true });
      }
      if (goal && (menuTrigger || (isList && hadFocus && action === 'delete-progress'))
          && key() === currentRoute && document.activeElement === document.body) {
        ((menuTrigger && document.querySelector(menuTrigger)) || document.querySelector(`#${goalCardAnchor(goal.id)}`) || document.querySelector('#fg-list-results'))
          ?.focus({ preventScroll: true });
      }
    }
  }

  async function submit(node) {
    if (node.dataset.busy || !node.reportValidity()) return;
    if (mutating || savingGoals.size) return;
    const data = Object.fromEntries(new FormData(node));
    const action = node.dataset.form.slice(3);
    if (action === 'filter') {
      if (data.updated_from && data.updated_to && data.updated_from > data.updated_to) {
        notify('开始日期不能晚于结束日期。', { error: true });
        return;
      }
      const nextSort = Object.hasOwn(goalSortLabels, data.sort) ? data.sort : 'updated';
      applyCompletedView(data.completed_view === 'open');
      const announceSort = nextSort !== sort;
      sort = nextSort;
      lifecycle = Object.hasOwn(labels, data.lifecycle) ? data.lifecycle : '';
      tagId = data.tag_id || '';
      collaboration = data.collaboration || '';
      updatedFrom = data.updated_from || '';
      updatedTo = data.updated_to || '';
      node.closest?.('[popover]')?.hidePopover();
      offset = 0;
      return refresh({ resultsOnly: true, announceSort });
    }
    if (listPending || loadedRoute !== key() || !snapshot) return;
    captureEditDrafts();
    const current = key();
    const formKey = draftKey(node);
    drafts.set(formKey, data);
    node.dataset.busy = 'yes';
    mutating = true;
    node.querySelector('[type=submit]').disabled = true;
    const [, , tab] = route();
    const item = goalItem(node.dataset.goal);
    try {
      let path, method = 'POST', body, destination;
      const goal = item?.goal;
      if (action === 'goal-create') {
        const title = (data.title || '').trim();
        if (!title) throw new Error('请输入目标标题。');
        path = '/api/goals';
        method = 'POST';
        body = { title, content: data.content || '' };
      } else if (action === 'add-tag') {
        const name = (data.tag_name || '').trim();
        if (!name) throw new Error('请输入标签名称。');
        let target = (snapshot.allTags || []).find((tag) => tag.name === name);
        if (!target) {
          const created = await request('/api/journal/tags', 'POST', { name });
          target = created.tag;
        }
        await request('/api/journal/tag-relations', 'POST', {
          tag_id: target.id, application_type: 'goal', application_id: goal.id,
        });
        drafts.delete(formKey);
        notify('已添加标签。');
        await refresh();
        return;
      } else if (action === 'description-edit') {
        path = `/api/goals/${goal.id}`; method = 'PATCH';
        body = {
          ...(data.title !== undefined ? { title: data.title.trim() || goal.title } : {}),
          content: data.content, expected_row_version: goal.row_version,
        };
      } else if (action === 'inline-progress-create' || action === 'inline-progress-edit') {
        const creating = action === 'inline-progress-create';
        const row = creating ? null : findProgress(node.dataset.id, item);
        const parentId = Number(node.dataset.parent);
        path = creating ? `/api/goals/${goal.id}/progress` : `/api/progress/${row.id}`;
        method = creating ? 'POST' : 'PATCH';
        body = { title: data.title, content: data.content,
          expected_versions: parents(item),
          ...(creating ? { progress_type: 'todo', parent_id: parentId,
            position: Math.max(-1, ...item.todos.map((p) => p.position ?? 0)) + 1 }
            : { expected_row_version: row.row_version }) };
      } else if (action === 'link') {
        const target = data.goal_id ? Number(data.goal_id) : null;
        path = `/api/entries/${tab}/goal-link`; method = target ? 'POST' : 'DELETE';
        body = { goal_id: target, expected_goal_id: snapshot.entry.goal?.id || null, expected_versions: allVersions() };
        destination = `journal/${tab}`;
      }
      if (!path) return;
      if (method === 'POST' && action !== 'link') {
        const previous = pending.get(formKey);
        const fingerprint = JSON.stringify(body);
        const requestId = previous?.fingerprint === fingerprint ? previous.requestId : crypto.randomUUID();
        pending.set(formKey, { fingerprint, requestId });
        body.requestId = requestId;
      }
      const result = await request(path, method, body);
      const confirmation = data.target_user_id && action.startsWith('inline-progress-')
        ? await sendSavedTodo(request, result.progress?.id, data.target_user_id) : '已保存。';
      drafts.delete(formKey); pending.delete(formKey);
      const creatingGoal = action === 'goal-create';
      if (creatingGoal) editors.delete('0:goal-create:new');
      else if (node.dataset.editor) editors.delete(node.dataset.editor);
      if (action === 'link') updateEntry(result);
      if (current !== key()) return;
      if (creatingGoal) {
        // Close the submitted form even if the shell defers rendering during a refresh.
        node.closest?.('.fg-create-goal-card')?.remove();
        render();
        restoreDraft();
      }
      notify(confirmation);
      if (destination) location.hash = `#${destination}`;
      else {
        await refresh({ resultsOnly: current === 'goals' });
        if (current === 'goals' && key() === current && document.activeElement === document.body) {
          if (creatingGoal) {
            document.querySelector('[data-action="fg-add-goal"]')?.focus({ preventScroll: true });
            return;
          }
          const trigger = action === 'inline-progress-edit'
            ? document.querySelector(`[popovertarget="fg-todo-menu-${node.dataset.id}"]`) : null;
          (trigger || document.querySelector(`#${goalCardAnchor(goal.id)}`))?.focus({ preventScroll: true });
        }
      }
    } catch (failure) {
      const message = `${failure.message} 输入已保留。${failure.message.includes('edited') || failure.message.includes('变化') ? '重新加载后可再次提交。' : ''}`;
      node.querySelector('.fg-error').textContent = message;
      node.querySelector('.fg-error').insertAdjacentHTML('beforeend', button('reload', '重新加载并保留输入'));
    } finally {
      delete node.dataset.busy;
      mutating = false;
      const submitButton = node.querySelector('[type=submit]');
      if (submitButton) submitButton.disabled = false;
    }
  }
  return { owns, view, refresh, click, submit, captureDisclosures, dismissTodoHighlight, openOptions, openCardTodos, setSearch };
}

function closeCalendar(form) {
  form.querySelector('#goal-calendar').hidden = true;
  for (const button of form.querySelectorAll('[data-field]')) button.setAttribute('aria-expanded', 'false');
}

function pickFilterDate(button, action) {
  const form = button.form;
  const box = form.querySelector('#goal-calendar');
  const { updated_from: start, updated_to: end } = form.elements;
  const today = updateDates(1)[1];
  let field = button.dataset.field || box.dataset.field;
  let month = box.dataset.month;
  if (action === 'date') {
    if (!box.hidden && field === box.dataset.field) return closeCalendar(form);
    form.querySelector('details').open = false;
    month = (form.elements[field].value || start.value || end.value || today).slice(0, 7);
  } else if (action === 'date-prev' || action === 'date-next') {
    const date = new Date(`${month}-01T00:00:00Z`);
    date.setUTCMonth(date.getUTCMonth() + (action === 'date-prev' ? -1 : 1));
    if (date.getUTCFullYear() < 1 || date.getUTCFullYear() > 9999) return;
    month = date.toISOString().slice(0, 7);
  } else {
    const input = form.elements[field];
    input.value = button.dataset.value || '';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    if (input !== start || !start.value || end.value) {
      closeCalendar(form);
      form.querySelector(`[data-field="${field}"]`).focus();
      return;
    }
    field = end.name;
  }
  box.hidden = false;
  box.dataset.field = field;
  box.dataset.month = month;
  for (const trigger of form.querySelectorAll('[data-field]')) {
    trigger.setAttribute('aria-expanded', String(trigger.dataset.field === field));
  }
  const grid = calendarGrid(month, (date, day) => {
    const selected = date === start.value || date === end.value;
    const between = start.value && start.value < date && date < end.value;
    return `<button type="button" data-action="fg-date-day" data-value="${date}" aria-label="${date}"
      class="calendar-day${between ? ' in-range' : ''}" aria-pressed="${selected}"${date === today ? ' aria-current="date"' : ''}>${day}</button>`;
  });
  box.querySelector('.filter-calendar').innerHTML = calendarView(month, grid, 'fg-date');
  if (action === 'date-day') {
    box.querySelector(`[data-value="${start.value}"]`)?.focus({ preventScroll: true });
  } else if (action !== 'date') {
    box.querySelector(`[data-action="fg-${action}"]`)?.focus({ preventScroll: true });
  }
  box.scrollIntoView({ block: 'nearest' });
}

export function syncFilterTags(select) {
  const tags = select.closest('details');
  tags.querySelector('summary span').textContent = select.selectedOptions[0]?.text || '全部标签';
  if (!tags.open) return;
  tags.querySelector('.goal-tag-options').innerHTML = Array.from(select.options,
    option => tagRow(option.text, option.value, option.selected)).join('');
  filterGoalTags(tags.querySelector('input'));
}

export function bindGoalMenu() {
  document.addEventListener('keydown', event => {
    if (event.key !== 'Enter' || event.isComposing || !event.target.matches?.('#fg-filter-form .filter-tags input')) return;
    event.preventDefault();
    const matches = event.target.form.querySelectorAll('[data-filter-tag]:not([hidden])');
    if (matches.length === 1) matches[0].click();
  });
  document.addEventListener('toggle', ({ target }) => {
    if (!target.matches('#fg-filter-form .filter-tags[open]')) return;
    closeCalendar(target.closest('form'));
    const search = target.querySelector('input');
    search.value = '';
    syncFilterTags(target.querySelector('select'));
    search.focus();
    target.scrollIntoView({ block: 'nearest' });
  }, true);
  document.addEventListener('beforetoggle', ({ target, newState }) => {
    if (target.id === 'fg-filter-panel' && newState === 'open') {
      closeCalendar(target.querySelector('form'));
      target.querySelector('details').open = false;
      target.scrollTop = 0;
    }
    if (target.id === 'goal-detail-management' && newState === 'open') {
      target.querySelector('details').open = false;
    }
  }, true);
  document.addEventListener('input', ({ target }) => {
    if (target.matches('#goal-calendar input')) {
      const { updated_from: from, updated_to: to } = target.form.elements;
      for (const input of [from, to]) {
        target.form.querySelector(`[data-field="${input.name}"] span`).textContent =
          input.value || (input === from ? '开始日期' : '结束日期');
      }
      for (const button of target.form.querySelectorAll('[data-days]')) {
        const [start, end] = updateDates(Number(button.dataset.days));
        const active = from.value === start && to.value === end;
        button.classList.toggle('active', active);
        button.setAttribute('aria-pressed', String(active));
      }
    }
    if (target.matches('#goal-detail-management [name="tag_name"], .filter-tags input')) filterGoalTags(target);
  });
  document.addEventListener('click', ({ target }) => {
    const choice = target.closest('#fg-filter-form [data-filter-tag]');
    if (choice) {
      const tags = choice.closest('details');
      const select = choice.form.elements.tag_id;
      select.value = choice.dataset.filterTag;
      tags.open = false;
      syncFilterTags(select);
      tags.querySelector('summary').focus();
      return;
    }
    const option = target.closest('#goal-detail-management [data-goal-tag]');
    if (!option) return;
    option.form.elements.tag_name.value = option.dataset.goalTag;
    option.form.requestSubmit();
  });
}

function filterGoalTags(input) {
  const query = input.value.trim().toLowerCase();
  for (const option of input.form.querySelectorAll('[data-goal-tag]')) {
    option.hidden = !option.dataset.goalTag.toLowerCase().includes(query);
  }
  const empty = input.form.querySelector('.filter-tags .filter-caption');
  if (empty) empty.hidden = !!input.form.querySelector('[data-goal-tag]:not([hidden])');
}