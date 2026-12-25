import { localDate, shiftDay } from './data.js';
import { reviewRange } from './state.js';
import { icon } from './icons.js';

const weekdays = ['一', '二', '三', '四', '五', '六', '日'];
const names = { daily: '日历', weekly: '周历', monthly: '月历' };

export function reviewCalendarRange(cursor) {
  const month = new Date(`${cursor.slice(0, 7)}-01T12:00:00`);
  const blanks = (month.getDay() + 6) % 7;
  const days = new Date(month.getFullYear(), month.getMonth() + 1, 0, 12).getDate();
  const rows = Math.ceil((blanks + days) / 7);
  return { first: shiftDay(month, -blanks), last: shiftDay(month, rows * 7 - blanks - 1), rows, blanks, days };
}

export function dailyCalendarLabel(day, marked) {
  return `${day}${marked ? '，有日报' : ''}`;
}

export function reviewCalendar(kind, selected, cursor, now = new Date(), dailyDates = new Set(), { inline = false, plan = false } = {}) {
  const prefix = plan ? 'daily-plan-calendar' : 'fr-calendar';
  const month = new Date(`${cursor.slice(0, 7)}-01T12:00:00`);
  const year = month.getFullYear();
  const today = localDate(now);
  const current = reviewRange(kind, 0, now, now).start;
  const option = (start, label, body, extraClass = '') => `<button type="button"
    class="review-calendar-option ${extraClass} ${start === selected.start ? 'selected' : ''} ${start === current ? 'today' : ''}"
    data-action="${prefix}-select" data-value="${start}" aria-label="${label}"
    aria-pressed="${start === selected.start}" ${!plan && start > current ? 'disabled' : ''}>${body}</button>`;
  let content;
  if (kind === 'monthly') {
    content = `<div class="review-month-grid">${Array.from({ length: 12 }, (_, i) => {
      const start = `${year}-${String(i + 1).padStart(2, '0')}-01`;
      return option(start, `${year} 年 ${i + 1} 月`, `${i + 1} 月`);
    }).join('')}</div>`;
  } else {
    const { first, rows } = reviewCalendarRange(cursor);
    const heading = `<div class="review-calendar-weekdays">${weekdays.map((day) => `<span>${day}</span>`).join('')}</div>`;
    if (kind === 'daily') {
      content = heading + `<div class="review-day-grid">${Array.from({ length: rows * 7 }, (_, i) => {
        const day = shiftDay(`${first}T12:00:00`, i);
        const hasReview = dailyDates.has(day);
        const classes = [day.slice(0, 7) !== cursor.slice(0, 7) ? 'outside' : '', hasReview ? 'has-review' : ''].join(' ');
        return option(day, dailyCalendarLabel(day, hasReview), Number(day.slice(-2)), classes);
      }).join('')}</div>`;
    } else {
      content = heading + `<div class="review-week-grid">${Array.from({ length: rows }, (_, i) => {
        const start = shiftDay(`${first}T12:00:00`, i * 7);
        const range = reviewRange('weekly', 0, `${start}T12:00:00`, now);
        const days = Array.from({ length: 7 }, (_, j) => {
          const day = shiftDay(`${start}T12:00:00`, j);
          return `<span class="${day.slice(0, 7) !== cursor.slice(0, 7) ? 'outside' : ''} ${day > today ? 'future' : ''}">${Number(day.slice(-2))}</span>`;
        }).join('');
        return option(start, `${range.start} 至 ${range.end}`, `<span class="review-week-days">${days}</span><small>${range.title}</small>`);
      }).join('')}</div>`;
    }
  }
  const title = kind === 'monthly' ? `${year} 年` : `${year} 年 ${month.getMonth() + 1} 月`;
  const unit = kind === 'monthly' ? '年' : '个月';
  if (inline) {
    if (kind !== 'monthly') {
      const { blanks, days: count } = reviewCalendarRange(cursor);
      content = `<div class="calendar-grid">${weekdays.map(day => `<span class="calendar-weekday">${day}</span>`).join('')}${'<span></span>'.repeat(blanks)}${Array.from({ length: count }, (_, i) => {
        const day = shiftDay(month, i);
        const start = kind === 'weekly' ? reviewRange(kind, 0, `${day}T12:00:00`, now).start : day;
        const active = start === selected.start;
        const marked = kind === 'daily' && dailyDates.has(day);
        const label = kind === 'weekly' ? `${day} 所在周` : dailyCalendarLabel(day, marked);
        return `<button type="button" class="calendar-day${day === today ? ' today' : ''}" data-action="${prefix}-select" data-value="${start}" aria-label="${label}" title="${label}"
          aria-pressed="${active}" ${active ? 'aria-current="date"' : ''} ${marked ? 'data-heat="2"' : ''} ${!plan && start > current ? 'disabled' : ''}>${i + 1}</button>`;
      }).join('')}</div>`;
    }
    return `<section class="card review-calendar calendar-card" id="review-period-picker" aria-label="${names[kind]}">
      <div class="calendar-header"><strong>${title}</strong><div>${[['prev', '上', 'left'], ['next', '下', 'chevron']].map(([action, direction, glyph]) =>
        `<button class="icon-button" type="button" data-action="${prefix}-${action}" title="${direction}一${unit}" aria-label="${direction}一${unit}">${icon(glyph)}</button>`).join('')}</div></div>${content}</section>`;
  }
  return `<section class="card review-calendar" id="review-period-picker" ${inline ? '' : 'popover="auto" role="dialog"'} aria-label="${names[kind]}">
    ${inline ? '' : `<div class="review-calendar-heading"><h2>${names[kind]}</h2><button type="button" class="text-button" data-action="fr-calendar-close">${icon('chevron-up-outline')}收起</button></div>`}
    <div class="review-calendar-navigation">
      <button type="button" class="text-button" data-action="${prefix}-prev" aria-label="上一${unit}">←</button>
      <strong>${title}</strong>
      <button type="button" class="text-button" data-action="${prefix}-next" aria-label="下一${unit}">→</button>
    </div>${content}${plan ? '' : `<p class="review-calendar-hint">选择${kind === 'daily' ? '日期' : kind === 'weekly' ? '一整周' : '月份'}，查看对应回顾。${kind === 'daily' ? '圆点表示当天已有日报。' : ''}</p>`}
  </section>`;
}