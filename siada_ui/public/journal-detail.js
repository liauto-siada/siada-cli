import { confirmAction, prepareDialog } from './dialogs.js';
import { escapeText as esc } from './text.js';
import { icon } from './icons.js';
import { formatDate, formatTime } from './data.js';
import { createJournalCardDetails, journalSupplements } from './journal-card-details.js';
import { detailBackLink } from './detail-back.js';
import { todoEditor } from './todo-editor.js';
import { bindCollaboratorPicker, sendSavedTodo } from './collaborator-picker.js';

const lifecycleLabels = { pending: '未开始', active: '进行中', completed: '已完成' };
const reviewLabels = { daily: '日报', weekly: '周报', monthly: '月报' };
const version = (goal) => ({ table: 'goals', id: goal.id, row_version: goal.row_version });
const dateLabel = (date) => date || '未排期';
const option = (value, label, active) =>
  `<option value="${esc(value)}"${String(value) === String(active) ? ' selected' : ''}>${esc(label)}</option>`;
const button = (action, label, extra = '') =>
  `<button type="button" data-note-action="${action}" ${extra}>${label}</button>`;
const reviewLabel = (review) => {
  if (!review) return '关联回顾';
  const kind = reviewLabels[review.review_type] || '回顾';
  return `${kind} · ${review.start_date}`;
};
const reviewHref = (review) => `#reviews/${encodeURIComponent(review.review_type)}/${encodeURIComponent(review.start_date)}`;
const toDatetimeLocal = (iso) => (iso ? iso.slice(0, 16) : '');
const toBackendTime = (value) => {
  if (!value) return null;
  const trimmed = value.trim().replace('T', ' ');
  return /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/.test(trimmed) ? `${trimmed}:00` : trimmed;
};

export function createJournalDetail({
  canCollaborate = () => false,
  request, saveEntry, resaveEntry, saveMeaning, updateEntry, historyFor, loadRecordingHistory, renderBody, renderImages,
  copyText = (text) => navigator.clipboard.writeText(text), implement, notify, workspace,
}) {
  const pages = new Map();
  const goalReads = new Map();
  const goalWrites = new Map();
  let root;
  let drawer;

  function page(entry) {
    const key = `siada:journal-detail:${encodeURIComponent(workspace())}:${entry.id}:${entry.recordedAt}`;
    if (!pages.has(key)) {
      let draft;
      try { draft = localStorage.getItem(`${key}:draft`) ?? undefined; } catch {}
      pages.set(key, {
        key, entry, draft, deletions: new Map(),
        editingBody: draft !== undefined, status: draft !== undefined ? '正文有未保存的修改' : '已保存',
      });
    }
    const note = pages.get(key);
    if (entry !== note.entry || !note.goal) {
      if (entry.linkedTodos && entry.linkedGoal) {
        note.goal = { goal: entry.linkedGoal, todos: entry.linkedTodos, scoped: true };
        note.goalError = '';
      } else if (entry.goalId !== note.entry.goalId) {
        note.goal = null;
        note.goalError = '';
      }
    }
    note.entry = entry;
    return note;
  }

  function todos(note) {
    const remote = note.goal?.goal.id === Number(note.entry.goalId) ? note.goal.todos : [];
    return remote.filter((row) => (note.goal.scoped
      ? row.parent_id === Number(note.entry.goalId)
      : row.relations.some(({ entry_id }) => entry_id === Number(note.entry.id)))
      && !note.deletions.has(String(row.id)))
      .sort((a, b) => a.position - b.position || a.id - b.id);
  }

  function todoMarkup(row) {
    const done = row.status === 'done';
    return `<li class="note-todo${done ? ' is-done' : ''}" data-note-todo="${esc(row.id)}">
      <input type="checkbox" data-note-field="status" aria-label="完成 ${esc(row.title)}" ${done ? 'checked' : ''}>
      <div class="note-todo-main">
        <input class="note-field note-todo-title" data-note-field="title" maxlength="160" aria-label="待办标题" value="${esc(row.title)}">
        <textarea rows="2" class="note-field note-todo-description" data-note-field="content" maxlength="10000"
          aria-label="待办说明" placeholder="补充待办说明…">\n${esc(row.content || '')}</textarea>
        <div class="note-todo-meta">
          <span class="note-chip">${esc(dateLabel(row.scheduled_date))}</span>
          ${row.estimated_hours ? `<span class="note-chip">约 ${esc(row.estimated_hours)} 小时</span>` : ''}
          <a class="note-todo-link" href="#progress/${esc(row.id)}" data-navigation-anchor="note-todo-${esc(row.id)}">待办详情 ${icon('upRight')}</a>
        </div>
      </div>
      <div class="note-todo-actions">
        ${button('implement', '实现', done ? 'disabled' : '')}
        ${button('edit-todo', icon('pencil'), 'aria-label="编辑待办" title="编辑待办"')}
        ${button('remove-todo', icon('trash-outline'), 'aria-label="删除待办" title="删除待办"')}
      </div>
    </li>`;
  }

  function todoSection(note) {
    const rows = todos(note);
    return `<div class="note-section-heading">
      <h2>待办事项 <span class="note-count" data-note-count role="status">${rows.filter((row) => row.status === 'done').length} / ${rows.length} 完成</span></h2>
      ${button('add-todo', `${icon('plus')}添加待办`)}
      </div>
      ${note.goalError ? `<p role="alert">${esc(note.goalError)} ${button('retry-todos', '重试')}</p>` : ''}
      ${rows.length ? `<ul class="note-todos">${rows.map(todoMarkup).join('')}</ul>`
        : `<p class="note-muted">${note.entry.goalId && !note.goal && !note.goalError ? '正在读取待办…'
          : note.entry.goalId ? '暂无待办' : '先关联目标，即可在此维护同步到目标页的待办事项'}</p>`}
      ${[...note.deletions].filter(([, deletion]) => !deletion.committing).map(([id, { row }]) =>
        `<p class="note-undo" role="status">已移除「${esc(row.title)}」${button('undo-todo', '撤销', `data-todo="${esc(id)}"`)}</p>`).join('')}`;
  }

  function timeline(note, history = historyFor(note.entry)) {
    const supplements = journalSupplements(note);
    const organized = note.entry.recordType === 'organized';
    if (!history.length && !supplements.length && organized) {
      return '<p class="note-muted">正在读取原始问答会话…</p>';
    }
    const original = history.length || organized ? history : [{
      role: 'user', text: note.entry.content, createdAt: note.entry.recordedAt,
    }];
    const messages = [...original, ...supplements];
    return `<ol class="note-timeline">${messages.map((message, index) => {
      const ai = message.role === 'assistant';
      const inlineImages = new Set();
      const inline = !ai && message.text?.includes('attachment:');
      return `<li class="${ai ? 'is-ai' : ''}"><div class="note-timeline-meta">
        <strong>${index >= original.length ? '我 · 补充记录' : ai ? 'Siada · 追问' : index === 0 ? '我 · 原始记录' : '我 · 回答'}</strong>
        ${message.createdAt ? `<time datetime="${esc(message.createdAt)}" title="${esc(formatDate(message.createdAt, { year: 'numeric' }))}">${formatTime(message.createdAt)}</time>` : ''}
        </div>${inline ? `<div class="journal-markdown">${renderBody({ images: message.images || note.entry.images }, message.text, inlineImages)}</div>`
          : `<p>${esc(ai ? message.content?.summary ?? message.content ?? message.text : message.text)}</p>`}
        ${renderImages(message.images?.filter(url => !inlineImages.has(url)))}</li>`;
    }).join('')}</ol>`;
  }

  function associationChips(entry) {
    const goalHref = entry.goalId
      ? `#goals/${encodeURIComponent(entry.goalId)}/from-record-${encodeURIComponent(entry.id)}` : '';
    const goalChip = entry.linkedGoal
      ? `<span class="note-byline-group">
          <a class="note-byline-link" href="${esc(goalHref)}" data-note-goal-link>${icon('target')}<span>目标 · ${esc(entry.linkedGoal.title)}</span></a>
          ${button('goals', '切换', 'class="note-byline-switch" aria-haspopup="dialog" aria-label="切换关联目标"')}
        </span>`
      : button('goals', `${icon('target')}<span data-note-goal-title>关联目标</span>`,
        'class="note-chip note-goal" aria-haspopup="dialog" aria-label="关联目标"');
    const topicChip = entry.linkedTopic
      ? `<span class="note-byline-group">
          <a class="note-byline-link" href="#topics/${esc(entry.linkedTopic.id)}">笔记本 · ${esc(entry.linkedTopic.name)}</a>
          <a class="note-byline-switch" href="#topics/link/${esc(entry.id)}" aria-label="切换关联笔记本主题">切换</a>
        </span>`
      : `<a class="note-byline-link" href="#topics/link/${esc(entry.id)}" aria-label="关联笔记本主题">关联笔记本</a>`;
    const reviewChip = entry.linkedReview
      ? `<span class="note-byline-group">
          <a class="note-byline-link" href="${esc(reviewHref(entry.linkedReview))}">${esc(reviewLabel(entry.linkedReview))}</a>
          <a class="note-byline-switch" href="#reviews/link/${esc(entry.id)}" aria-label="切换关联回顾">切换</a>
        </span>`
      : `<a class="note-byline-link" href="#reviews/link/${esc(entry.id)}" aria-label="关联回顾">关联回顾</a>`;
    const occurredText = entry.occurredAt
      ? `发生于 ${formatDate(entry.occurredAt, { year: 'numeric' })} ${formatTime(entry.occurredAt)}`
      : '发生时间：未设置';
    const occurredChip = button('occurred-time', `<span data-note-occurred>${esc(occurredText)}</span>`,
      'class="note-chip" aria-haspopup="dialog" aria-label="修改发生时间"');
    return `${occurredChip}
      <span class="note-byline-dot" aria-hidden="true">·</span>${goalChip}
      <span class="note-byline-dot" aria-hidden="true">·</span>${topicChip}
      <span class="note-byline-dot" aria-hidden="true">·</span>${reviewChip}`;
  }

  function meaningBox(entry) {
    if (!entry.important && !entry.whyImportant) return '';
    return `<form class="note-meaning-box" data-note-form="meaning">
      <label for="note-meaning-input">我想记住（重要原因）</label>
      <div class="note-meaning-row">
        <textarea id="note-meaning-input" name="meaning" maxlength="10000" placeholder="写下为什么想记住这条记录…">${esc(entry.whyImportant || '')}</textarea>
        <button type="submit" class="button button-secondary button-small">保存原因</button>
      </div>
    </form>`;
  }

  function render(entry, {
    back = detailBackLink('#journal', '所有随手记', icon('left')),
    body, extras, editing, legacyEditor, canDelete, generation = '',
  }) {
    const note = page(entry);
    const bodyText = note.draft ?? body;
    const inlineImages = new Set();
    const preview = editing ? '' : renderBody(entry, bodyText, inlineImages);
    const extraMarkup = typeof extras === 'function' ? extras(inlineImages).trim() : extras;
    return `<div class="note-page" data-note-page="${esc(note.key)}" data-navigation-anchor="note-${esc(entry.id)}">
      <nav class="note-toolbar" aria-label="记录工具栏"><div class="note-toolbar-inner">
        <div class="note-toolbar-left">${back}<span class="note-slash" aria-hidden="true">/</span>
          <span class="note-save" data-note-status data-saved="${note.status === '已保存'}" role="status">${esc(note.status)}</span>
        </div><div class="note-toolbar-actions">
          ${editing ? '' : button('star', `${icon('bookmark')}<span>${entry.important ? '已标为重要' : '标为重要'}</span>`,
            `class="note-star" aria-label="${entry.important ? '已标为重要' : '标为重要'}" aria-pressed="${Boolean(entry.important)}"`)}
            ${button('copy', `${icon('copy')}复制 Markdown`)}
            <button type="button" data-action="entry-edit" data-id="${esc(entry.id)}">${icon('pencil')}完整编辑</button>
            ${canDelete ? `<button type="button" data-action="entry-delete" data-id="${esc(entry.id)}">${icon('trash-outline')}删除记录</button>` : ''}
        </div>
      </div></nav>
      <article class="note-sheet">
        <header>
          <div class="note-byline">
            <time datetime="${esc(entry.recordedAt)}" title="记录保存时间">记录于 ${formatDate(entry.recordedAt, { year: 'numeric', weekday: 'long' })} · ${formatTime(entry.recordedAt)}</time>
          </div>
          <div data-note-meaning>${meaningBox(entry)}</div>
        </header>
        ${generation}
        ${editing ? legacyEditor : `<section class="note-body">
          <div class="note-section-heading">
            <h2>${icon(entry.recordType === 'organized' ? 'sparkles' : 'journal')}${entry.recordType === 'organized' ? '整理后正文' : '正文'}</h2>
            ${button('edit-body', note.editingBody ? '完成编辑' : `${icon('pencil')}编辑正文`, 'data-note-edit-body')}
          </div>
          <div class="journal-markdown" data-note-preview ${note.editingBody ? 'hidden' : ''}>${preview}</div>
          <textarea rows="6" class="note-field note-body-input" data-note-body aria-label="记录正文"
            ${note.editingBody ? '' : 'hidden'} maxlength="${entry.markdownImport ? 100000 : 32000}">\n${esc(bodyText)}</textarea>
        </section>`}
        ${extraMarkup ? `<div class="note-extras">${extraMarkup}</div>` : ''}
        <section class="note-section" data-note-todos>${todoSection(note)}</section>
        <section class="note-section note-properties" aria-label="时间与关联">
          <label class="note-link-row"><span>发生时间</span>
            <input type="datetime-local" data-note-occurred value="${esc(toDatetimeLocal(entry.occurredAt))}">
          </label>
          <div class="note-association-lists">${Object.entries({
            goal: ['目标', entry.linkedGoal?.title],
            topic: ['笔记本', entry.linkedTopic?.name],
            review: ['回顾', entry.linkedReview && reviewLabel(entry.linkedReview)],
          }).map(([kind, [label, current]]) =>
            `<div class="note-link-row"><span>${label}</span><button type="button" data-load-link-kind="${kind}"
              aria-label="选择${label}">${esc(current || '不关联')}</button><select aria-label="${label}"
              data-link-kind="${kind}" hidden disabled><option>读取中…</option></select></div>`).join('')}</div>
        </section>
        <section class="note-section note-history">
          <h2>原始输入 <span data-note-history-count>${Math.max(1, historyFor(entry).length) + journalSupplements(note).length} 条</span></h2>
          <div data-note-timeline>${timeline(note)}</div>
        </section>
      </article></div>`;
  }

  const active = (note) => !note.closed && root?.dataset.notePage === note.key && root.isConnected;

  function setStatus(note, status) {
    note.status = status;
    if (active(note)) {
      const label = root.querySelector('[data-note-status]');
      if (label) {
        label.dataset.saved = String(status === '已保存');
        label.textContent = status;
      }
    }
  }

  function refreshTodos(note, focus) {
    cards.refreshTodos(note);
    if (!active(note)) return;
    const target = root.querySelector('[data-note-todos]');
    if (target) target.innerHTML = todoSection(note);
    if (focus) root.querySelector(focus)?.focus({ preventScroll: true });
  }

  function refreshHeader(note) {
    if (!active(note)) return;
    const meaning = root.querySelector('[data-note-meaning]');
    if (meaning) meaning.innerHTML = meaningBox(note.entry);
  }

  async function readTodos(note, refresh = false) {
    const goalId = note.entry.goalId;
    const entryId = note.entry.id;
    if (!goalId || (!refresh && String(note.goal?.goal.id) === goalId)) return;
    if (note.loadingGoal === goalId) return goalReads.get(entryId)?.catch(() => {});
    const previousGoal = note.goal;
    note.loadingGoal = goalId;
    note.goalError = '';
    const reading = goalReads.get(entryId) || request(`/api/entries/${encodeURIComponent(entryId)}/todos`)
      .then((data) => ({ ...data, scoped: true }))
      .catch((error) => {
        if (error.code !== 'business_services_unavailable') throw error;
        return request(`/api/goals/${encodeURIComponent(goalId)}`);
      });
    goalReads.set(entryId, reading);
    try {
      const data = await reading;
      if (note.entry.goalId === goalId && note.goal === previousGoal) {
        note.goal = String(data.goal?.id) === goalId ? data : null;
      }
    } catch (error) {
      if (note.entry.goalId === goalId && note.goal === previousGoal) note.goalError = error.message;
    } finally {
      if (goalReads.get(entryId) === reading) goalReads.delete(entryId);
      if (note.loadingGoal === goalId) note.loadingGoal = null;
      if (note.entry.goalId === goalId && !note.closed) refreshTodos(note);
    }
  }

  async function flushBody(note) {
    clearTimeout(note.bodyTimer);
    if (note.savingBody || note.draft === undefined || note.closed) return;
    const value = note.draft;
    if (!value.trim()) return setStatus(note, '正文不能为空');
    note.savingBody = true;
    setStatus(note, '正在保存并触发后台整理…');
    let failed = false;
    try {
      await mutate(note, async () => {
        note.entry = resaveEntry
          ? await resaveEntry(note.entry.id, value, note.entry.important)
          : await saveEntry(note.entry.id, { content: value });
      });
      if (note.draft === value) {
        delete note.draft;
        try { localStorage.removeItem(`${note.key}:draft`); } catch {}
      }
      refreshHeader(note);
      setStatus(note, note.draft === undefined ? '已保存' : '正在保存…');
    } catch (error) {
      failed = true;
      setStatus(note, '保存失败 · 点击编辑后重试');
      notify(error.message, { error: true });
    } finally {
      note.savingBody = false;
      if (note.draft !== undefined && (!failed || note.draft !== value)) void flushBody(note);
    }
  }

  function endBodyEdit(note) {
    note.editingBody = false;
    const input = root.querySelector('[data-note-body]');
    const preview = root.querySelector('[data-note-preview]');
    input.hidden = true;
    preview.innerHTML = renderBody(note.entry, input.value);
    preview.hidden = false;
    root.querySelector('[data-note-edit-body]').innerHTML = `${icon('pencil')}编辑正文`;
    void flushBody(note);
  }

  function showDrawer(title, content) {
    drawer?.close();
    const panel = document.createElement('dialog');
    panel.className = 'note-drawer';
    panel.setAttribute('aria-labelledby', 'note-drawer-title');
    panel.innerHTML = `<header><h2 id="note-drawer-title">${title}</h2>
      <form method="dialog"><button aria-label="关闭" title="关闭">${icon('close')}</button></form></header>${content}`;
    document.body.append(panel);
    panel.addEventListener('close', () => { panel.remove(); if (drawer === panel) drawer = null; }, { once: true });
    drawer = panel;
    panel.showModal();
    return panel;
  }

  async function saveOccurredTime(note, input) {
    if (!input.validity.valid) return;
    const next = toBackendTime(input.value);
    try {
      await mutate(note, async () => {
        note.entry = await saveEntry(note.entry.id, { occurred_time: next });
      });
    } catch (error) {
      if (toBackendTime(input.value) === next) input.value = toDatetimeLocal(note.entry.occurredAt);
      notify(error.message, { error: true });
    }
  }

  async function mountLinkList(note, select) {
    const kind = select.dataset.linkKind;
    const choices = [];
    const currentId = () => Number(kind === 'goal' ? note.entry.goalId
      : kind === 'topic' ? note.entry.linkedTopic?.id : note.entry.linkedReview?.id) || null;
    try {
      if (kind === 'topic') choices.push(...(await request('/api/topics')).items);
      else {
        while (select.isConnected) {
          const { items, total } = await request(`/api/${kind}s?limit=100&offset=${choices.length}`);
          choices.push(...items.map(item => kind === 'goal' ? item.goal : item));
          if (!items.length || choices.length >= total) break;
        }
      }
      if (!select.isConnected) return;
      const selected = currentId() || '';
      select.innerHTML = option('', '不关联', selected) + choices.map(item =>
        option(item.id, kind === 'goal' ? item.title : kind === 'topic' ? item.name : reviewLabel(item), selected)).join('');
      select.disabled = false;
    } catch (error) {
      select.replaceChildren(new Option(error.message));
      const retry = document.createElement('button');
      retry.type = 'button';
      retry.textContent = '重新读取';
      retry.onclick = () => { retry.remove(); void mountLinkList(note, select); };
      select.after(retry);
      return;
    }
    select.addEventListener('change', async event => {
      const next = Number(event.target.value) || null;
      select.disabled = true;
      try {
        await mutate(note, async () => {
          const current = currentId();
          if (current === next) return;
          const payload = { [`${kind}_id`]: next, [`expected_${kind}_id`]: current };
          if (kind === 'goal') {
            if (note.deletions.size) throw new Error('请先完成待办删除。');
            if (todos(note).length && !await confirmAction('切换关联目标？', '切换后会解除当前待办关联。', '确认切换')) return;
            payload.expected_versions = choices.filter(item => [current, next].includes(item.id)).map(version);
          } else if (kind === 'review') {
            payload.updates = {};
            for (const id of [current, next].filter(Boolean)) {
              const review = await request(`/api/reviews/${id}`);
              const entryId = Number(note.entry.id);
              const sources = review.sources.map(source => source.id).filter(source => source !== entryId);
              if (id === next) sources.push(entryId);
              payload.updates[id] = { expected_row_version: review.row_version, content: review.content, source_entry_ids: sources };
            }
          }
          const detail = await request(`/api/entries/${note.entry.id}/${kind}-link`, next ? 'POST' : 'DELETE', payload);
          if (note.closed) return;
          page(updateEntry(detail));
          if (kind === 'goal' && active(note)) {
            refreshTodos(note);
            if (select.isConnected) {
              const replacement = select.cloneNode(false);
              select.replaceWith(replacement);
              void mountLinkList(note, replacement);
            }
          }
          notify('关联已保存。');
        });
      } catch (error) { notify(error.message, { error: true }); }
      finally {
        select.value = String(currentId() || '');
        select.disabled = false;
      }
    });
  }

  function chooseGoal(note, trigger) {
    return prepareDialog(trigger, async signal => {
      const choices = [];
      for (let offset = 0; ;) {
        const { items, total } = await request(`/api/goals?limit=100&offset=${offset}`);
        choices.push(...items.map(({ goal }) => goal));
        offset += items.length;
        if (signal.aborted || !active(note) || !items.length || offset >= total) break;
      }
      return choices;
    }, choices => {
      if (!active(note)) return;
      const panel = showDrawer('关联目标', `<form class="note-drawer-form">
        <label>目标<select name="goal" aria-label="目标">${option('', '不关联目标', note.entry.goalId || '')}${choices.map((goal) =>
          option(goal.id, `${goal.title} · ${lifecycleLabels[goal.lifecycle] || goal.lifecycle}`, note.entry.goalId)).join('')}</select></label>
        ${note.entry.goalId ? `<a href="#goals/${encodeURIComponent(note.entry.goalId)}/from-record-${encodeURIComponent(note.entry.id)}">打开当前目标 ${icon('upRight')}</a>` : ''}
        <div class="dialog-actions"><button type="button" class="button button-secondary">取消</button>
        <button type="submit" class="button button-primary">保存关联</button></div></form>`);
      const form = panel.querySelector('.note-drawer-form');
      form.querySelector('[type=button]').addEventListener('click', () => panel.close());
      form.addEventListener('submit', (event) => {
        event.preventDefault();
        void submitDrawer(form, () => mutate(note, async () => {
          const current = Number(note.entry.goalId) || null;
          const next = Number(form.elements.goal.value) || null;
          if (current === next) return;
          if (note.deletions.size) throw new Error('请先撤销删除，或等待待办删除完成。');
          if (todos(note).length
            && !await confirmAction('切换关联目标？', '这条记录将解除与原目标待办的关联，待办仍会保留在原目标中。', '确认切换')) return false;
          const expected = choices.filter((goal) => [current, next].includes(goal.id)).map(version);
          const detail = await request(`/api/entries/${note.entry.id}/goal-link`, next ? 'POST' : 'DELETE', {
            goal_id: next, expected_goal_id: current, expected_versions: expected,
          });
          if (note.closed) return;
          page(updateEntry(detail));
          if (active(note)) {
            refreshHeader(note);
            refreshTodos(note);
          }
          notify(next ? '目标关联已更新。' : '已解除目标关联。');
        }));
      });
    }, error => {
      if (active(note)) showDrawer('关联目标', `<p role="alert">${esc(error.message)}</p>`);
    });
  }

  async function submitDrawer(form, submit) {
    const panel = form.closest('dialog');
    const submitButton = form.querySelector('[type="submit"]');
    if (submitButton.disabled) return;
    submitButton.disabled = true;
    try {
      if (await submit() !== false) panel.close();
    } catch (error) {
      notify(error.message, { error: true });
      let feedback = form.querySelector('[role="alert"]');
      if (!feedback) {
        feedback = document.createElement('p');
        feedback.setAttribute('role', 'alert');
        form.append(feedback);
      }
      feedback.textContent = error.message;
    } finally { submitButton.disabled = false; }
  }

  async function updateTodo(note, row, changes) {
    note.goal = await request(`/api/progress/${row.id}`, 'PATCH', {
      ...changes, expected_row_version: row.row_version, expected_versions: [version(note.goal.goal)],
    });
  }

  function editTodo(note, row) {
    if (!row && !note.entry.goalId) {
      notify('请先关联一个目标，再添加待办事项。');
      root?.querySelector('[data-load-link-kind="goal"]:not([hidden]), [data-link-kind="goal"]:not([hidden])')?.focus();
      return;
    }
    const editor = todoEditor(row, '',
      `<button type="button" class="button button-secondary button-small" data-cancel-todo>${icon('close')}取消</button>`, true);
    const panel = showDrawer(row ? '编辑待办' : '添加待办', editor + (row ? `
      <div class="note-todo-links">
        ${row.status !== 'done' ? button('implement', '实现') : ''}
        <a class="button button-secondary" href="#progress/${esc(row.id)}">打开待办详情 ${icon('upRight')}</a>
      </div>` : ''));
    const form = panel.querySelector('.fg-card-editor');
    if (canCollaborate() && (!row || (row.source_type === 'self_created' && row.collaboration_status === 0))) {
      bindCollaboratorPicker(form, request);
    }
    form.querySelector('[data-cancel-todo]').addEventListener('click', () => panel.close());
    panel.querySelector('[data-note-action="implement"]')?.addEventListener('click', () => {
      panel.close();
      openImplementation(note, row);
    });
    panel.querySelector('a[href^="#progress/"]')?.addEventListener('click', (event) => {
      if (!event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) panel.close();
    });
    let pending;
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      void submitDrawer(form, async () => {
        const raw = Object.fromEntries(new FormData(form));
        const fields = {
          title: raw.title.trim(),
          content: raw.content,
        };
        if (!fields.title) throw new Error('请输入待办标题。');
        await mutateTodo(note, async () => {
          if (row) {
            const current = todos(note).find((item) => item.id === row.id);
            if (!current) throw new Error('这条待办已移除。');
            await updateTodo(note, current, fields);
          } else {
            if (!note.goal || String(note.goal.goal.id) !== note.entry.goalId) throw new Error('请先加载关联目标的待办。');
            const signature = JSON.stringify(fields);
            if (pending?.signature !== signature) pending = { signature, id: crypto.randomUUID() };
            note.goal = await request(`/api/goals/${note.entry.goalId}/progress`, 'POST', {
              ...fields, requestId: pending.id, parent_id: Number(note.entry.goalId), progress_type: 'todo',
              source_entry_id: Number(note.entry.id), expected_versions: [version(note.goal.goal)],
              position: note.goal.scoped ? null : Math.max(-1, ...note.goal.todos.map((item) => item.position)) + 1,
            });
          }
          if (raw.target_user_id) {
            notify(await sendSavedTodo(request, note.goal.progress?.id, raw.target_user_id));
            await readTodos(note, true);
          } else notify(row ? '待办已保存。' : '已添加待办。');
        });
        refreshTodos(note, '[data-note-action="add-todo"]');
      });
    });
    return panel;
  }

  function mutate(note, operation) {
    const next = (note.mutation || Promise.resolve()).then(() => {
      if (note.closed) throw new Error('工作空间已关闭。');
      return operation();
    });
    note.mutation = next.catch(() => {});
    return next;
  }

  async function mutateTodo(note, operation) {
    const goalId = note.entry.goalId;
    const writing = (goalWrites.get(goalId) || Promise.resolve()).then(() => mutate(note, async () => {
      if (note.entry.goalId !== goalId) throw new Error('关联目标已切换。');
      await operation();
      if (note.closed || !note.goal || note.goal.scoped || String(note.goal.goal.id) !== goalId) return;
      for (const other of pages.values()) {
        if (other === note || other.entry.goalId !== goalId) continue;
        other.goal = note.goal;
        other.goalError = '';
        cards.refreshTodos(other);
      }
    }));
    const settled = writing.catch(() => {});
    goalWrites.set(goalId, settled);
    try {
      await writing;
    } finally {
      if (goalWrites.get(goalId) === settled) goalWrites.delete(goalId);
    }
  }

  function openImplementation(note, row) {
    const content = row.content?.trim() ? row.content : '';
    const goalContext = note.entry.linkedGoal
      ? `\n\n所属目标：＠目标#${note.entry.linkedGoal.id}「${note.entry.linkedGoal.title}」` : '';
    void Promise.resolve(implement(
      `实现“${row.title}”待办事项${content ? `\n\n待办说明：\n${content}` : ''}${goalContext}`,
      { todoId: row.id, todoTitle: row.title, goalId: note.entry.linkedGoal?.id, hash: `#progress/${row.id}` },
    )).catch((error) => notify(error.message, { error: true }));
  }

  async function commitDeletion(note, id, deletion) {
    if (deletion.committing) return;
    clearTimeout(deletion.timer);
    deletion.committing = true;
    refreshTodos(note);
    try {
      await mutateTodo(note, async () => {
        const current = note.goal?.todos.find((item) => item.id === deletion.row.id);
        if (!current) return;
        await request(`/api/progress/${id}`, 'DELETE', {
          expected_row_version: current.row_version, expected_versions: [version(note.goal.goal)],
        });
        note.goal = { ...note.goal, todos: note.goal.todos.filter((item) => item.id !== deletion.row.id) };
        await readTodos(note, true);
        for (const other of pages.values()) {
          if (other === note || other.entry.goalId !== note.entry.goalId || !other.goal) continue;
          other.goal = { ...other.goal, goal: note.goal?.goal || other.goal.goal,
            todos: other.goal.todos.filter((item) => item.id !== current.id) };
          cards.refreshTodos(other);
        }
      });
    } catch (error) { notify(error.message, { error: true }); }
    finally { note.deletions.delete(id); refreshTodos(note); }
  }

  function removeTodo(note, row) {
    const id = String(row.id);
    if (note.deletions.has(id)) return;
    const deletion = { row };
    note.deletions.set(id, deletion);
    refreshTodos(note, `[data-todo="${CSS.escape(id)}"]`);
    deletion.timer = setTimeout(() => { void commitDeletion(note, id, deletion); }, 7000);
  }

  function undoTodo(note, id) {
    const deletion = note.deletions.get(id);
    if (!deletion || deletion.committing) return;
    clearTimeout(deletion.timer);
    note.deletions.delete(id);
    refreshTodos(note, `[data-note-todo="${CSS.escape(id)}"] [data-note-action="remove-todo"]`);
  }

  function flush(entryId) {
    for (const note of pages.values()) {
      if (entryId && String(note.entry.id) !== String(entryId)) continue;
      if (note.draft !== undefined) void flushBody(note);
      for (const [id, deletion] of [...note.deletions]) {
        void commitDeletion(note, id, deletion);
      }
    }
  }

  function clearEntry(entryId) {
    for (const [key, note] of [...pages]) {
      if (String(note.entry.id) !== String(entryId)) continue;
      note.closed = true;
      clearTimeout(note.bodyTimer);
      for (const deletion of note.deletions.values()) clearTimeout(deletion.timer);
      note.deletions.clear();
      try {
        localStorage.removeItem(key);
        localStorage.removeItem(`${key}:draft`);
      } catch {}
      pages.delete(key);
    }
    if (root && !pages.has(root.dataset.notePage)) drawer?.close();
  }

  function mount(element) {
    const changed = root?.dataset.notePage !== element?.dataset.notePage;
    if (root && changed) {
      const previous = pages.get(root.dataset.notePage);
      if (previous) flush(previous.entry.id);
      drawer?.close();
    }
    root = element;
    if (!root) return;
    const note = pages.get(root.dataset.notePage);
    const occurredInput = root.querySelector('input[data-note-occurred]');
    occurredInput.addEventListener('change', () => void saveOccurredTime(note, occurredInput));
    if (changed && !note.entry.linkedTodos) void readTodos(note);
    for (const trigger of root.querySelectorAll('[data-load-link-kind]')) {
      trigger.addEventListener('click', async () => {
        const select = trigger.nextElementSibling;
        trigger.hidden = true;
        select.hidden = false;
        await mountLinkList(note, select);
        if (select.isConnected && !select.disabled) select.focus();
      }, { once: true });
    }
    let composing = false;
    const onInput = (event) => {
      const field = event.target;
      if (composing || event.isComposing) return;
      if (field.matches('[data-note-body]')) {
        note.draft = field.value;
        try { localStorage.setItem(`${note.key}:draft`, note.draft); } catch {}
        setStatus(note, '正在保存…');
        clearTimeout(note.bodyTimer);
        note.bodyTimer = setTimeout(() => void flushBody(note), 500);
      }
    };
    root.addEventListener('compositionstart', () => { composing = true; });
    root.addEventListener('compositionend', (event) => { composing = false; onInput(event); });
    root.addEventListener('input', onInput);
    root.addEventListener('keydown', (event) => {
      if (event.key !== 'Enter' || event.isComposing || composing || event.keyCode === 229) return;
      if (event.target.matches('[data-note-field="title"]')) {
        event.preventDefault();
        event.target.blur();
      }
    });
    root.addEventListener('change', async (event) => {
      const field = event.target;
      const key = field.dataset.noteField;
      if (!key) return;
      const id = field.closest('[data-note-todo]').dataset.noteTodo;
      const row = todos(note).find((item) => String(item.id) === id);
      if (!row) return;
      const value = key === 'status' ? field.checked ? 'done' : 'todo'
        : key === 'title' ? field.value.trim() : field.value;
      setStatus(note, '正在保存…');
      try {
        if (key === 'title' && !value) throw new Error('请输入待办标题。');
        await mutateTodo(note, () => {
          const current = todos(note).find((item) => String(item.id) === id);
          if (!current) return;
          return updateTodo(note, current, { [key]: value });
        });
        if (key === 'status') {
          const rows = todos(note);
          if (active(note)) root.querySelector('[data-note-count]').textContent = `${rows.filter((item) => item.status === 'done').length} / ${rows.length} 完成`;
          field.closest('.note-todo').classList.toggle('is-done', field.checked);
          field.closest('.note-todo').querySelector('[data-note-action="implement"]').disabled = field.checked;
          if (note.goal?.goal.lifecycle === 'completed') notify('目标下的待办已全部完成，目标已完成。');
        }
        setStatus(note, '已保存');
      } catch (error) {
        if (key === 'status') field.checked = row.status === 'done';
        else field.value = row[key] ?? '';
        setStatus(note, '保存失败');
        notify(error.message, { error: true });
      }
    });
    root.addEventListener('submit', async (event) => {
      const form = event.target;
      if (form.dataset.noteForm !== 'meaning') return;
      event.preventDefault();
      const submitButton = form.querySelector('[type="submit"]');
      submitButton.disabled = true;
      try {
        const text = form.elements.meaning.value;
        await mutate(note, async () => {
          note.entry = await saveMeaning(note.entry.id, note.entry.important, text);
        });
        notify('重要原因已保存。');
      } catch (error) { notify(error.message, { error: true }); }
      finally { submitButton.disabled = false; }
    });
    root.addEventListener('click', async (event) => {
      const control = event.target.closest('[data-note-action]');
      if (!control && event.target.closest('[data-note-preview]') && !event.target.closest('a, button, img')
        && document.getSelection()?.isCollapsed) {
        root.querySelector('[data-note-edit-body]').click();
      }
      if (!control) return;
      const row = todos(note).find((item) => String(item.id) === control.closest('[data-note-todo]')?.dataset.noteTodo);
      switch (control.dataset.noteAction) {
        case 'edit-body': {
          if (note.editingBody) { endBodyEdit(note); break; }
          note.editingBody = true;
          root.querySelector('[data-note-preview]').hidden = true;
          const input = root.querySelector('[data-note-body]');
          input.hidden = false;
          control.textContent = '完成编辑';
          input.focus();
          break;
        }
        case 'goals': void chooseGoal(note, control); break;
        case 'retry-todos': void readTodos(note, true); break;
        case 'add-todo': editTodo(note); break;
        case 'edit-todo': if (row) editTodo(note, row); break;
        case 'remove-todo': if (row) removeTodo(note, row); break;
        case 'implement': if (row) openImplementation(note, row); break;
        case 'undo-todo': undoTodo(note, control.dataset.todo); break;
        case 'copy':
          try {
            const captureBody = root.querySelector('#entry-capture')?.value;
            const text = captureBody ?? root.querySelector('[data-note-body]')?.value ?? note.entry.content;
            await copyText(text);
            notify('已复制 Markdown');
          } catch { notify('复制 Markdown 失败，请重试。', { error: true }); }
          break;
        case 'star':
          control.disabled = true;
          try {
            await mutate(note, async () => {
              note.entry = await saveEntry(note.entry.id, { important: !note.entry.important });
            });
            const star = active(note) && root.querySelector('[data-note-action="star"]');
            if (star) {
              star.setAttribute('aria-pressed', String(note.entry.important));
              star.setAttribute('aria-label', note.entry.important ? '已标为重要' : '标为重要');
              star.lastElementChild.textContent = note.entry.important ? '已标为重要' : '标为重要';
            }
            refreshHeader(note);
          } catch (error) { notify(error.message, { error: true }); }
          finally { control.disabled = false; }
          break;
      }
    });
  }

  function closeWorkspace() {
    for (const note of pages.values()) {
      note.closed = true;
      clearTimeout(note.bodyTimer);
      for (const deletion of note.deletions.values()) clearTimeout(deletion.timer);
    }
    pages.clear();
    goalReads.clear();
    goalWrites.clear();
    drawer?.close();
  }

  const cards = createJournalCardDetails({
    pages, page, todos, readTodos, updateTodo, mutateTodo, editTodo, removeTodo, undoTodo,
    openImplementation, timeline, loadRecordingHistory, notify,
  });
  return { render, mount, flush, clearEntry, closeWorkspace, renderCard: cards.render, mountCards: cards.mount };
}
