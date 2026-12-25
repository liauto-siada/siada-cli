import { escapeText as esc } from './text.js';

function localDetails(note) {
  try {
    const data = JSON.parse(localStorage.getItem(note.key));
    return data && typeof data === 'object' ? data : {};
  } catch {
    return {};
  }
}

export function journalSupplements(note) {
  const messages = localDetails(note).messages;
  return Array.isArray(messages) ? messages : [];
}

const hasGoalTodos = (entry) => entry.goalId
  && entry.applicationReferences?.some((item) => item.application_type === 'todo');
const retry = (action) => `<button type="button" data-card-retry="${action}">重试</button>`;

export function createJournalCardDetails({
  pages, page, todos, readTodos, updateTodo, mutateTodo, editTodo, removeTodo, undoTodo,
  openImplementation, timeline, loadRecordingHistory, notify,
}) {

  function renderTodos(note) {
    const rows = todos(note);
    const error = note.goalError && hasGoalTodos(note.entry)
      ? `<p class="note-card-feedback" role="status">待办读取失败 ${retry('todos')}</p>` : '';
    const tags = localDetails(note).tags;
    const list = rows.length ? `<ul class="note-card-todos" aria-label="待办事项">${rows.map((row) => {
      const id = String(row.id);
      const done = row.status === 'done';
      const tag = row.tag || tags?.[id];
      return `<li class="${done ? 'is-done' : ''}" data-note-todo="${esc(id)}">
        <input type="checkbox" aria-label="完成 ${esc(row.title)}" ${done ? 'checked' : ''}
          ${note.cardPending?.has(id) ? 'aria-disabled="true"' : ''}>
        <details${note.cardOpenTodos?.has(id) ? ' open' : ''}>
          <summary>${esc(row.title)}</summary>
          ${row.content ? `<p class="note-card-todo-description">${esc(row.content)}</p>` : ''}
          <div class="note-card-todo-meta">
            ${tag ? `<span># ${esc(tag)}</span>` : ''}
            ${row.scheduled_date ? `<time datetime="${esc(row.scheduled_date)}">${esc(row.scheduled_date)}</time>` : ''}
            ${row.estimated_hours ? `<span>约 ${esc(row.estimated_hours)} 小时</span>` : ''}
          </div>
          <div class="note-card-todo-actions">
            <button type="button" data-card-todo-action="implement" aria-label="实现 ${esc(row.title)}"${done ? ' disabled' : ''}>实现</button>
            <button type="button" data-card-todo-action="edit" aria-label="编辑 ${esc(row.title)}" aria-haspopup="dialog">编辑</button>
            <button type="button" data-card-todo-action="remove" aria-label="删除 ${esc(row.title)}">删除</button>
            <a href="#progress/${encodeURIComponent(id)}" aria-label="待办详情 ${esc(row.title)}">待办详情</a>
          </div>
        </details>
      </li>`;
    }).join('')}</ul>` : '';
    const undo = [...note.deletions].filter(([, deletion]) => !deletion.committing).map(([id, { row }]) =>
      `<div class="note-card-feedback note-card-todo-actions"><span role="status">已移除「${esc(row.title)}」</span>
        <button type="button" data-card-todo-action="undo" data-todo="${esc(id)}" aria-label="撤销删除 ${esc(row.title)}">撤销</button>
      </div>`).join('');
    const add = note.entry.goalId
      ? '<button type="button" class="note-card-add-todo" data-card-todo-action="add" aria-haspopup="dialog">添加待办</button>' : '';
    return `${error}${list}${undo}${add}`;
  }

  function refreshTodos(note) {
    if (!note.card?.isConnected) return;
    const list = note.card.querySelector('[data-note-card-todos]');
    const focused = list.contains(document.activeElement) ? document.activeElement : null;
    const id = focused?.closest('[data-note-todo]')?.dataset.noteTodo;
    list.innerHTML = renderTodos(note);
    if (!focused) return;
    const action = focused.dataset.cardTodoAction;
    if (id) {
      const selector = action ? `[data-card-todo-action="${CSS.escape(action)}"]`
        : focused.tagName === 'SUMMARY' ? 'summary' : focused.tagName === 'A' ? 'a' : 'input';
      (todoElement(note, id)?.querySelector(selector) || list.querySelector(`[data-todo="${CSS.escape(id)}"]`))
        ?.focus({ preventScroll: true });
    } else if (action) {
      (list.querySelector(`[data-todo="${CSS.escape(focused.dataset.todo || '')}"]`)
        || list.querySelector('[data-card-todo-action="add"]'))?.focus({ preventScroll: true });
    }
  }

  function todoElement(note, id) {
    return note.card?.querySelector(`[data-note-todo="${CSS.escape(id)}"]`);
  }

  async function handleTodoAction(note, control) {
    const action = control.dataset.cardTodoAction;
    const id = control.closest('[data-note-todo]')?.dataset.noteTodo || control.dataset.todo;
    if (action === 'undo') {
      undoTodo(note, id);
      todoElement(note, id)?.querySelector('[data-card-todo-action="remove"]')?.focus({ preventScroll: true });
      return;
    }
    if (action === 'add') {
      if (control.disabled) return;
      control.disabled = true;
      try { await readTodos(note); }
      finally { control.disabled = false; }
      if (note.closed || !note.card?.isConnected) return;
      if (note.goalError) return notify('待办读取失败，请重试。', { error: true });
    }
    const row = todos(note).find((item) => String(item.id) === id);
    if (action === 'add' || (action === 'edit' && row)) {
      const panel = editTodo(note, row);
      panel?.addEventListener('close', () => {
        const trigger = row ? todoElement(note, id)?.querySelector('[data-card-todo-action="edit"]')
          : note.card?.querySelector('[data-card-todo-action="add"]');
        trigger?.focus({ preventScroll: true });
      }, { once: true });
    } else if (row && action === 'remove') {
      removeTodo(note, row);
      note.card?.querySelector(`[data-todo="${CSS.escape(id)}"]`)?.focus({ preventScroll: true });
    } else if (row && action === 'implement' && row.status !== 'done' && !note.cardPending.has(id)) {
      openImplementation(note, row);
    }
  }

  function renderHistory(note) {
    if (note.cardHistoryError === note.entry) {
      return `<p class="note-card-feedback" role="status">归档读取失败 ${retry('history')}</p>${timeline(note)}`;
    }
    if (!note.entry.recordingPath || note.entry.recordingHistory || note.entry.recording?.id === null) return timeline(note);
    if (note.cardHistoryEntry === note.entry) return timeline(note, note.cardHistory);
    return '<p class="note-card-feedback" role="status">正在读取原始记录…</p>';
  }

  function refreshHistory(note) {
    const target = note.card?.querySelector('[data-note-timeline]');
    if (!note.closed && target?.isConnected) target.innerHTML = renderHistory(note);
  }

  async function readHistory(note) {
    const entry = note.entry;
    if (entry.recordingPath && !entry.recordingHistory && entry.recording?.id !== null
      && note.cardHistoryEntry !== entry && note.cardHistoryLoading !== entry) {
      note.cardHistoryLoading = entry;
      note.cardHistoryError = null;
      refreshHistory(note);
      try {
        const history = await loadRecordingHistory(entry);
        if (note.entry === entry) {
          note.cardHistory = history;
          note.cardHistoryEntry = entry;
        }
      } catch {
        if (note.entry === entry) note.cardHistoryError = entry;
      } finally {
        if (note.cardHistoryLoading === entry) note.cardHistoryLoading = null;
      }
    }
    refreshHistory(note);
  }

  function render(entry) {
    const note = page(entry);
    return `<div class="note-card-inline" data-note-card="${esc(note.key)}">
      <div data-note-card-todos>${renderTodos(note)}</div>
      <details class="note-history"${note.cardHistoryOpen ? ' open' : ''}>
        <summary><span class="note-history-chevron" aria-hidden="true"></span>原始记录与补充</summary>
        <div data-note-timeline>${note.cardHistoryOpen ? renderHistory(note) : ''}</div>
        <form class="note-append">
          <input name="text" required maxlength="10000" aria-label="补充原始记录" placeholder="补充一条记录…" value="${esc(note.cardDraft || '')}">
          <button type="submit">追加</button>
        </form>
      </details>
    </div>`;
  }

  async function changeStatus(note, field) {
    const id = field.closest('[data-note-todo]').dataset.noteTodo;
    const status = field.checked ? 'done' : 'todo';
    const goalId = note.entry.goalId;
    note.cardPending.add(id);
    field.setAttribute('aria-disabled', 'true');
    try {
      await mutateTodo(note, async () => {
        const row = todos(note).find((item) => String(item.id) === id);
        if (!row || note.entry.goalId !== goalId) throw new Error('这条待办已移除。');
        await updateTodo(note, row, { status });
      });
    } catch (error) {
      if (note.closed) return;
      notify(error.message, { error: true });
      await readTodos(note, true);
    } finally {
      note.cardPending.delete(id);
      if (!note.closed) refreshTodos(note);
    }
  }

  function bindCard(card, note) {
    note.card = card;
    note.cardPending ??= new Set();
    note.cardOpenTodos ??= new Set();
    const history = card.querySelector('.note-history');
    const form = history.querySelector('form');
    card.addEventListener('toggle', (event) => {
      if (!card.isConnected) return;
      if (event.target === history) {
        note.cardHistoryOpen = history.open;
        if (history.open && !history.querySelector('[data-note-timeline]').hasChildNodes()) void readHistory(note);
        return;
      }
      const id = event.target.closest('[data-note-todo]')?.dataset.noteTodo;
      if (!id) return;
      if (event.target.open) note.cardOpenTodos.add(id);
      else note.cardOpenTodos.delete(id);
    }, true);
    card.addEventListener('click', (event) => {
      if (event.target.matches('input[type="checkbox"][aria-disabled="true"]')) event.preventDefault();
      const action = event.target.closest('[data-card-retry]')?.dataset.cardRetry;
      if (action === 'todos') void readTodos(note, true);
      if (action === 'history') void readHistory(note);
      const control = event.target.closest('[data-card-todo-action]');
      if (control) void handleTodoAction(note, control).catch((error) => notify(error.message, { error: true }));
    });
    card.addEventListener('change', (event) => {
      if (event.target.matches('input[type="checkbox"]')) void changeStatus(note, event.target);
    });
    const input = form.elements.text;
    input.addEventListener('input', () => { note.cardDraft = input.value; });
    let composing = false;
    form.addEventListener('compositionstart', () => { composing = true; });
    form.addEventListener('compositionend', () => { composing = false; });
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      const text = input.value.trim();
      if (composing || !text) return;
      try {
        const messages = [...journalSupplements(note), { text, role: 'user', createdAt: new Date().toISOString() }];
        localStorage.setItem(note.key, JSON.stringify({ ...localDetails(note), messages }));
        input.value = note.cardDraft = '';
        refreshHistory(note);
        input.focus({ preventScroll: true });
      } catch (error) { notify(error.message, { error: true }); }
    });
    if (history.open && note.cardHistoryError !== note.entry) void readHistory(note);
    if (hasGoalTodos(note.entry) && !note.entry.linkedTodos && note.cardGoalEntry !== note.entry) {
      note.cardGoalEntry = note.entry;
      void readTodos(note, true);
    }
  }

  function mount(container) {
    for (const note of pages.values()) {
      if (note.card && !note.card.isConnected) note.card = null;
    }
    for (const card of container.querySelectorAll('[data-note-card]')) {
      const note = pages.get(card.dataset.noteCard);
      if (note.card !== card) bindCard(card, note);
    }
  }

  return { render, mount, refreshTodos };
}