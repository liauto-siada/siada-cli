import { escapeText as esc } from './text.js';
import { icon } from './icons.js';

const INBOX = '/api/journal/messages';
const timeZone = 'Asia/Shanghai';
const dayKey = new Intl.DateTimeFormat('sv-SE', { timeZone });
const clock = new Intl.DateTimeFormat('zh-CN', { timeZone, hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
const dayLabel = new Intl.DateTimeFormat('zh-CN', { timeZone, month: 'long', day: 'numeric' });
const weekday = new Intl.DateTimeFormat('zh-CN', { timeZone, weekday: 'long' });
const fullDate = new Intl.DateTimeFormat('zh-CN', { timeZone, dateStyle: 'long' });
const identifier = (value) => /^[1-9]\d*$/.test(String(value)) ? String(value) : '';

export function createUserMessages({ request, render, updateBadge, navigate, notify, enabled, route, openText }) {
  let items = [];
  let cursor = null;
  let loaded = '';
  let error = '';
  let loading = false;
  let busy = false;
  let readingAll = false;
  let unreadCount = 0;
  let listRequest = 0;
  let countRequest = 0;
  let accountGeneration = 0;
  let openingTodo = null;

  const owns = () => enabled() && route()[0] === 'messages';
  const filter = () => route()[1] === 'unread' ? 'unread' : 'all';

  function reset() {
    accountGeneration++;
    listRequest++;
    countRequest++;
    items = [];
    cursor = null;
    loaded = error = '';
    unreadCount = 0;
    loading = busy = readingAll = false;
    openingTodo = null;
    updateBadge(0);
  }

  async function refreshCount() {
    if (!enabled()) return;
    const ticket = ++countRequest;
    try {
      const result = await request(`${INBOX}/unread-count`);
      if (ticket !== countRequest || !enabled()) return;
      const hadUnread = unreadCount > 0;
      unreadCount = Number.isSafeInteger(result.unread_count) && result.unread_count > 0 ? result.unread_count : 0;
      updateBadge(unreadCount);
      if (hadUnread !== (unreadCount > 0) && owns() && !loading && !readingAll && !items.some(item => item.read_status === 0)) render();
    } catch {
      // Keep the last available count while the service is unreachable.
    }
  }

  async function refresh({ append = false } = {}) {
    if (!owns() || (append && (!cursor || loading))) return;
    const current = filter();
    const ticket = ++listRequest;
    const query = new URLSearchParams({ filter: current });
    if (append) query.set('cursor', cursor);
    else {
      items = [];
      cursor = null;
      void refreshCount();
    }
    const active = () => ticket === listRequest && owns() && filter() === current;
    loaded = current;
    error = '';
    loading = true;
    render();
    try {
      const result = await request(`${INBOX}?${query}`);
      if (!active()) return;
      const seen = new Set(items.map(({ id }) => id));
      items = items.concat(result.items.filter(({ id }) => !seen.has(id)));
      cursor = result.next_cursor;
    } catch (failure) {
      if (active()) error = failure.message;
    } finally {
      if (ticket === listRequest) loading = false;
      if (active()) render();
    }
  }

  function messageList() {
    const now = Date.now();
    const today = dayKey.format(now);
    const yesterday = dayKey.format(now - 86400000);
    const groups = new Map();
    for (const item of items) {
      const date = new Date(item.sent_at);
      const key = item.sent_at && Number.isFinite(date.valueOf()) ? dayKey.format(date) : '';
      if (!groups.has(key)) {
        const label = !key ? '未知日期' : key === today ? '今天' : key === yesterday ? '昨天'
          : key.slice(0, 4) === today.slice(0, 4) ? `${dayLabel.format(date)} ${weekday.format(date)}` : fullDate.format(date);
        groups.set(key, { label, rows: [] });
      }
      groups.get(key).rows.push(messageRow(item, key ? date : null));
    }
    return Array.from(groups.values(), ({ label, rows }) =>
      `<section class="jm-day"><h2>${label}</h2><ul class="journal-message-list">${rows.join('')}</ul></section>`).join('');
  }

  function messageRow(message, date) {
    const id = identifier(message.id);
    const body = message.message_body || {};
    const todo = message.message_type === 'todo_share';
    const plain = message.message_type === 'text';
    const unread = message.read_status === 0;
    const todoId = identifier(body.entity_id);
    const available = todo && todoId && body.entity_status === 'available';
    const time = date ? `<time datetime="${date.toISOString()}" title="${fullDate.format(date)} ${clock.format(date)}（北京时间）">${clock.format(date)}</time>` : '';
    const sender = esc(message.sender_user_id);
    const content = todo ? body.entity_message : plain ? body.text : '当前版本无法展示这条消息';
    const tag = available ? 'a' : plain ? 'button' : 'div';
    const attrs = available ? `href="#progress/${todoId}" data-action="jm-open" aria-label="打开待办：${sender}，${esc(content || '')}"`
      : plain ? `type="button" data-action="jm-text" aria-label="打开消息：${sender}，${esc(content || '')}"` : '';
    return `<li class="journal-message${unread ? ' is-unread' : ''}${available ? ' is-todo' : ''}">
      <${tag} class="jm-main" ${attrs} data-id="${id}">
        <span class="jm-symbol">${icon(available ? 'check' : todo ? 'clock' : plain ? 'chat' : 'info')}</span>
        <span class="jm-copy"><span class="jm-heading"><strong>${sender}</strong>${todo ? ' 分享了一条待办' : ''}</span>
          <span class="journal-message-body">${esc(content || '')}</span>
          ${todo && !available ? '<span class="jm-unavailable">待办已不可用</span>' : ''}
        </span>${time}
      </${tag}>
      ${unread ? `<button type="button" class="icon-button jm-read" data-action="jm-read" data-id="${id}" aria-label="标记已读：${sender}" title="标记已读">${icon('check')}</button>` : ''}
    </li>`;
  }

  function view() {
    const unread = filter() === 'unread';
    const pending = loaded !== filter() || (loading && !items.length);
    return `<section class="journal-messages">
      <header class="page-heading"><h1>消息</h1>
        <button type="button" class="icon-button fg-tip jm-read-all" data-action="jm-read-all"
          aria-label="全部标为已读" aria-busy="${readingAll}"
          ${readingAll || pending || (!unreadCount && !items.some(item => item.read_status === 0)) ? 'disabled' : ''}>
          ${icon('checks')}<span class="capture-tooltip" aria-hidden="true">全部标为已读</span>
        </button>
      </header>
      <nav class="period-switch review-period-switch journal-message-filters" aria-label="消息筛选">
        <a href="#messages"${unread ? '' : ' class="active" aria-current="page"'}>全部消息</a>
        <a href="#messages/unread"${unread ? ' class="active" aria-current="page"' : ''}>未读 <span data-message-count${unreadCount ? '' : ' hidden'}>${unreadCount || ''}</span></a>
      </nav>
      ${pending ? '<p class="jm-state" role="status">正在读取消息…</p>' : items.length ? messageList()
        : !error ? `<div class="jm-state">${icon(unread ? 'check' : 'inbox')}<h2>${unread ? '消息已全部读完' : '暂无消息'}</h2>
          ${unread ? '<a class="text-button" href="#messages">查看全部消息</a>' : '收到的消息和待办分享将在这里显示'}</div>` : ''}
      ${error ? `<div class="jm-state" role="alert">${icon('info')}<h2>消息加载失败</h2>${esc(error)}
        <button type="button" class="text-button" data-action="${cursor ? 'jm-more' : 'jm-reload'}">重新加载</button></div>` : ''}
      ${cursor && !error ? `<button type="button" class="text-button jm-more" data-action="jm-more"${loading ? ' disabled' : ''}>${loading ? '正在加载…' : '加载更多'}</button>` : ''}
    </section>`;
  }

  async function markRead(id) {
    const result = await request(`${INBOX}/${id}/read`, 'PUT', {});
    if (result.read_status !== 1) throw new Error('消息阅读状态未能确认。');
  }

  async function markAllRead() {
    if (busy || readingAll) return;
    const generation = accountGeneration;
    const active = () => generation === accountGeneration && enabled();
    const ids = new Set();
    const cursors = new Set();
    readingAll = true;
    render();
    try {
      // Collect the unread snapshot before writes change the paginated result.
      let next;
      do {
        const query = new URLSearchParams({ filter: 'unread', limit: '100' });
        if (next) query.set('cursor', next);
        const page = await request(`${INBOX}?${query}`);
        if (!active()) return;
        for (const item of page.items) {
          const id = identifier(item.id);
          if (!id) throw new Error('消息编号无效，请刷新后重试。');
          if (item.read_status === 0) ids.add(id);
        }
        next = page.next_cursor;
        if (next && cursors.has(next)) throw new Error('未读消息分页异常，请刷新后重试。');
        cursors.add(next);
      } while (next);

      const queue = [...ids];
      let failed = 0;
      for (let i = 0; i < queue.length; i += 4) {
        if (!active()) return;
        const results = await Promise.allSettled(queue.slice(i, i + 4).map(markRead));
        failed += results.filter(result => result.status === 'rejected').length;
      }
      if (active() && failed) throw new Error(`${failed} 条消息未能标为已读，请重试。`);
      if (active() && owns()) notify(ids.size ? `已将 ${ids.size} 条消息标为已读。` : '消息已全部读完。');
    } catch (failure) {
      if (active()) throw failure;
    } finally {
      if (generation === accountGeneration) {
        readingAll = false;
        if (owns()) await refresh();
        else await refreshCount();
      }
    }
  }

  async function click(element) {
    if (!owns()) return;
    const { action, id } = element.dataset;
    if (readingAll) return;
    if (action === 'jm-read-all') return markAllRead();
    if (action === 'jm-reload') return refresh();
    if (action === 'jm-more') return refresh({ append: true });
    const item = items.find((message) => identifier(message.id) === id);
    if (!item || busy) return;
    const todoId = action === 'jm-open' && item.message_type === 'todo_share'
      && item.message_body.entity_status === 'available' && identifier(item.message_body.entity_id);
    if (action === 'jm-open' && !todoId) return;
    const generation = accountGeneration;
    const current = filter();
    const stillHere = () => generation === accountGeneration && owns() && filter() === current;
    const wasUnread = item.read_status === 0;
    if (wasUnread) {
      busy = true;
      try {
        await markRead(id);
      } finally {
        if (generation === accountGeneration) busy = false;
      }
      if (generation !== accountGeneration) return;
      if (stillHere()) {
        const currentItem = items.find((message) => identifier(message.id) === id);
        if (currentItem) currentItem.read_status = 1;
        if (current === 'unread') items = items.filter((message) => identifier(message.id) !== id);
      }
      if (!todoId && stillHere()) {
        if (items.length || !cursor) render();
        else await refresh({ append: true });
      }
      void refreshCount();
    }
    if (todoId && stillHere()) {
      openingTodo = { id: todoId, filter: current };
      navigate(`#progress/${todoId}`, { trigger: element });
    }
    if (action === 'jm-text' && stillHere() && item.message_type === 'text') {
      openText(item.sender_user_id, item.message_body.text);
    }
  }

  function routeChanged() {
    const [page, id] = route();
    if (page !== 'progress' || openingTodo?.id !== id) openingTodo = null;
  }

  function progressLoaded(id, failure) {
    if (openingTodo?.id !== id) return false;
    const previous = openingTodo.filter;
    openingTodo = null;
    if (!['object_not_found', 'not_found'].includes(failure?.code)) return false;
    notify('待办已不可用。');
    navigate(previous === 'unread' ? '#messages/unread' : '#messages', { replace: true });
    return true;
  }

  return { owns, view, refresh, refreshCount, click, progressLoaded, routeChanged, reset, unreadCount: () => unreadCount };
}