import { icon } from './icons.js';

export function calendarTitle(monthKey) {
  const [year, month] = monthKey.split('-');
  return `${year} 年 ${Number(month)} 月`;
}

export function calendarGrid(monthKey, renderDay) {
  const month = new Date(`${monthKey}-01T12:00:00`);
  const count = new Date(month.getFullYear(), month.getMonth() + 1, 0).getDate();
  const blanks = (month.getDay() + 6) % 7;
  const weekdays = [...'一二三四五六日'].map(day => `<span class="calendar-weekday">${day}</span>`).join('');
  return weekdays + '<span></span>'.repeat(blanks) + Array.from({ length: count }, (_, i) =>
    renderDay(`${monthKey}-${String(i + 1).padStart(2, '0')}`, i + 1)).join('');
}

export function calendarView(monthKey, grid, prefix = 'calendar') {
  return `<div class="calendar-header"><strong>${calendarTitle(monthKey)}</strong><div>
    <button type="button" class="icon-button" data-action="${prefix}-prev" aria-label="上个月">${icon('left')}</button>
    <button type="button" class="icon-button" data-action="${prefix}-next" aria-label="下个月">${icon('chevron')}</button></div></div>
    <div class="calendar-grid" data-month="${monthKey}">${grid}</div>`;
}