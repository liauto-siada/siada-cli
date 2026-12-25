import { formatDate, localDate, REVIEW_PERIODS, shiftDay } from './data.js';
import { reviewRange } from './state.js';
import { reviewCalendar } from './review-calendar.js';
import { escapeText as esc } from './text.js';
import { icon } from './icons.js';
import { detailBackLink } from './detail-back.js';

export function createDailyPlanClient({ request, route, render, notify = () => {}, implement }) {
  let plan;
  let planError = '';
  let date;
  let calendarCursor = '';
  let ticket = 0;
  const savingIds = new Set();
  const owns = () => route()[0] === 'daily-plan';

  async function refresh(targetDate = '') {
    calendarCursor = '';
    const current = ++ticket;
    date = /^\d{4}-\d{2}-\d{2}$/.test(targetDate) ? targetDate : (date && targetDate === null ? date : localDate());
    plan = undefined;
    planError = '';
    render();
    try {
      const result = await request(`/api/daily-plan?${new URLSearchParams({ date })}`);
      if (current !== ticket || !owns()) return;
      plan = result;
      planError = '';
    } catch (failure) {
      if (current !== ticket || !owns()) return;
      plan = null;
      planError = failure?.message || '暂时无法读取今日规划。';
    }
    render();
  }

  async function setDate(nextDate) {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(nextDate || '')) return;
    await refresh(nextDate);
  }

  async function click(element) {
    const action = element.dataset.action;
    const currentDay = date || localDate();
    if (action === 'daily-plan-calendar-select') return setDate(element.dataset.value);
    if (action === 'daily-plan-calendar-prev' || action === 'daily-plan-calendar-next') {
      const month = new Date(`${(calendarCursor || currentDay).slice(0, 7)}-01T12:00:00`);
      month.setMonth(month.getMonth() + (action.endsWith('prev') ? -1 : 1));
      calendarCursor = localDate(month);
      render();
      document.querySelector(`[data-action="${action}"]`)?.focus({ preventScroll: true });
      return;
    }
    if (action === 'daily-plan-reload') return refresh(currentDay);
    if (action === 'daily-plan-prev') return refresh(shiftDay(currentDay, -1));
    if (action === 'daily-plan-next') return refresh(shiftDay(currentDay, 1));
    if (action === 'daily-plan-today') return refresh(localDate());
    if (action === 'daily-plan-toggle') {
      const todoId = String(element.dataset.todoId || '');
      const item = plan?.items?.find((entry) => String(entry.todo_id) === todoId);
      if (!item || savingIds.has(todoId)) return;
      savingIds.add(todoId);
      render();
      try {
        const expectedVersions = item.goal_id && item.goal_row_version != null
          ? [{ table: 'goals', id: Number(item.goal_id), row_version: Number(item.goal_row_version) }] : [];
        await request(`/api/progress/${todoId}`, 'PATCH', {
          status: 'done',
          expected_row_version: Number(item.row_version ?? 0),
          expected_versions: expectedVersions,
        });
        notify(`已完成「${item.title}」。`);
        await refresh(currentDay);
      } catch (failure) {
        notify(`无法更新待办：${failure.message}`);
      } finally {
        savingIds.delete(todoId);
        if (owns()) render();
      }
      return;
    }
    if (action === 'daily-plan-implement') {
      const todoId = String(element.dataset.todoId || '');
      const item = plan?.items?.find((entry) => String(entry.todo_id) === todoId);
      if (!item) return;
      if (!implement) { notify('当前服务无法实现待办事项。'); return; }
      const prompt = [item.title, item.content].map((value) => String(value || '').trim()).filter(Boolean).join('\n\n');
      await implement(prompt, { todoId: Number(todoId), todoTitle: item.title, goalId: item.goal_id, hash: `#progress/${todoId}` });
    }
  }

  function view(inlineCalendar = false) {
    const day = date || localDate();
    const today = localDate();
    const isToday = day === today;
    let content = '<p role="status">正在读取今日规划…</p>';
    if (plan === null) {
      content = `<p role="alert">${esc(planError || '暂时无法读取今日规划。')}</p>
        <button type="button" class="button button-secondary button-small" data-action="daily-plan-reload">${icon('refresh-outline')}重新加载</button>`;
    } else if (plan) {
      content = plan.items.length ? `<ul>${plan.items.map((item) => {
        const { title, reason, todo_id, row_version } = item;
        const validId = /^[1-9]\d*$/.test(String(todo_id || ''));
        const busy = savingIds.has(String(todo_id));
        const canToggle = validId && row_version != null;
        return `<li class="daily-plan-item">
          <div class="daily-plan-row">
            ${canToggle ? `<input type="checkbox" class="fg-check" data-action="daily-plan-toggle" data-todo-id="${esc(todo_id)}" aria-label="完成待办：${esc(title)}" ${busy ? 'disabled checked' : ''}>` : ''}
            <div class="daily-plan-main">
              ${validId ? `<a href="#progress/${esc(todo_id)}">${esc(title)}</a>` : `<strong>${esc(title)}</strong>`}
              <p>${esc(reason)}</p>
            </div>
            ${validId && implement ? `<button type="button" class="button button-secondary button-small" data-action="daily-plan-implement" data-todo-id="${esc(todo_id)}" ${busy ? 'disabled' : ''}>${icon('code-outline')}实现</button>` : ''}
          </div>
        </li>`;
      }).join('')}</ul>` : `<p>${isToday ? '今天暂无排期的待办。' : `${esc(day)} 暂无排期的待办。`}</p>`;
    }
    const reviewLinks = Object.entries(REVIEW_PERIODS).map(([type, item]) =>
      `<a href="#reviews/${type}/${reviewRange(type, 0, `${day}T12:00:00`).start}">${esc(item.label)}</a>`).join('');
    return `${detailBackLink('#reviews', '返回回顾')}
      ${inlineCalendar ? '<header class="page-heading review-workspace-heading"><h1 id="daily-plan-title">今日规划</h1></header>' : '<header class="page-heading"><div><h1 id="daily-plan-title">今日规划</h1>'}
      <p><time datetime="${day}">${formatDate(`${day}T12:00:00`, { year: 'numeric', weekday: 'long' })}</time></p>
      ${inlineCalendar ? '' : '</div></header>'}
      <div class="review-toolbar daily-plan-toolbar">
        <nav class="period-switch daily-plan-switch" aria-label="切换规划与回顾">
          <a class="active" href="#daily-plan" aria-current="page">今日规划</a>${reviewLinks}
        </nav>
        <div class="daily-plan-date-nav">
          <button type="button" class="button button-secondary button-small" data-action="daily-plan-prev">← 前一天</button>
          <input type="date" value="${esc(day)}" data-input="daily-plan-date" aria-label="选择规划日期">
          ${isToday ? '' : '<button type="button" class="button button-secondary button-small" data-action="daily-plan-today">回到今天</button>'}
          <button type="button" class="button button-secondary button-small" data-action="daily-plan-next">后一天 →</button>
        </div>
        ${inlineCalendar ? reviewCalendar('daily', { start: day }, calendarCursor || day, new Date(), new Set(), { inline: true, plan: true }) : ''}
      </div>
      <section class="card daily-plan" aria-labelledby="daily-plan-title">${content}</section>`;
  }

  return { owns, refresh, setDate, click, view };
}