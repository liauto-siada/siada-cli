import test from 'node:test';
import assert from 'node:assert/strict';
import { reviewCalendar } from '../public/review-calendar.js';
import { reviewRange } from '../public/state.js';
import { createReviewsClient } from '../public/reviews-client.js';

const now = new Date('2026-11-05T12:00:00');
const options = (html) => [...html.matchAll(/<button type="button"\s+class="review-calendar-option[\s\S]*?<\/button>/g)].map(([button]) => button);

test('The daily calendar uses Monday columns and includes spillover dates', () => {
  const html = reviewCalendar('daily', reviewRange('daily', 0, now, now), '2026-11-05', now);
  const days = options(html);
  assert.equal(days.length, 42);
  assert.match(days[0], /data-value="2026-10-26"/);
  assert.match(days.at(-1), /data-value="2026-12-06"/);
  assert.match(days.find((day) => day.includes('data-value="2026-11-05"')), /aria-pressed="true"/);
  assert.match(days.find((day) => day.includes('data-value="2026-11-06"')), /disabled/);
  assert.doesNotMatch(days.find((day) => day.includes('data-value="2026-10-31"')), /disabled/);
});

test('Daily review dots distinguish saved dates, including selected and spillover dates', () => {
  const dates = new Set(['2026-10-31', '2026-11-05']);
  const html = reviewCalendar('daily', reviewRange('daily', 0, now, now), '2026-11-05', now, dates);
  const days = options(html);
  const selected = days.find((day) => day.includes('data-value="2026-11-05"'));
  const spillover = days.find((day) => day.includes('data-value="2026-10-31"'));
  const empty = days.find((day) => day.includes('data-value="2026-11-04"'));
  assert.match(selected, /has-review/);
  assert.match(selected, /aria-pressed="true"/);
  assert.match(selected, /aria-label="2026-11-05，有日报"/);
  assert.match(spillover, /outside has-review/);
  assert.doesNotMatch(empty, /has-review|有日报/);
  assert.equal(days.filter((day) => day.includes('has-review')).length, 2);
  assert.match(html, /圆点表示当天已有日报/);
  const october = options(reviewCalendar('daily', reviewRange('daily', 0, now, now), '2026-10-01', now, dates));
  assert.match(october.find((day) => day.includes('data-value="2026-10-31"')), /has-review/);
});

test('The review client loads visible dates when flipping months and refreshes calendar markers', async (t) => {
  const originalDocument = Object.getOwnPropertyDescriptor(globalThis, 'document');
  t.after(() => {
    if (originalDocument) Object.defineProperty(globalThis, 'document', originalDocument);
    else delete globalThis.document;
  });
  globalThis.document = { querySelector: () => null };
  let dates = ['2026-10-31', '2026-11-05'];
  const requests = [];
  const client = createReviewsClient({
    route: () => ['reviews', 'daily', '2026-11-04'],
    render: () => {},
    request: async (url) => {
      requests.push(url);
      if (url.startsWith('/api/reviews/daily/by-date?')) return { review: null };
      if (url.startsWith('/api/reviews/generation-sources?')) return { items: [] };
      assert.ok(url.startsWith('/api/reviews/daily/dates?'), url);
      const params = new URL(url, 'http://localhost').searchParams;
      return { dates: dates.filter(day => day >= params.get('start_date') && day <= params.get('end_date')) };
    },
  });
  await client.refresh();
  await client.click({ dataset: { action: 'fr-calendar' } });
  assert.match(client.view(), /aria-label="2026-10-31，有日报"/);
  assert.match(client.view(), /aria-label="2026-11-05，有日报"/);
  assert.doesNotMatch(client.view(), /aria-label="2026-11-04，有日报"/);
  assert.ok(requests.includes('/api/reviews/daily/dates?start_date=2026-10-26&end_date=2026-12-06'));
  await client.click({ dataset: { action: 'fr-calendar-prev' } });
  assert.ok(requests.includes('/api/reviews/daily/dates?start_date=2026-09-28&end_date=2026-11-01'));
  assert.match(client.view(), /aria-label="2026-10-31，有日报"/);
  assert.doesNotMatch(client.view(), /aria-label="2026-11-05，有日报"/);
  await client.click({ dataset: { action: 'fr-calendar-next' } });
  dates = ['2026-11-04'];
  await client.refresh();
  assert.match(client.view(), /aria-label="2026-11-04，有日报"/);
  assert.doesNotMatch(client.view(), /aria-label="2026-11-05，有日报"/);
});

test('Late calendar responses cannot replace markers for the currently browsed month', async (t) => {
  const requests = new Map();
  const client = createReviewsClient({
    route: () => ['reviews', 'daily', '2026-11-04'],
    render() {},
    request: async (url) => {
      if (url.startsWith('/api/reviews/daily/by-date?')) return { review: null };
      if (url.startsWith('/api/reviews/generation-sources?')) return { items: [] };
      return new Promise(resolve => requests.set(url, resolve));
    },
  });
  const originalDocument = Object.getOwnPropertyDescriptor(globalThis, 'document');
  t.after(() => {
    if (originalDocument) Object.defineProperty(globalThis, 'document', originalDocument);
    else delete globalThis.document;
  });
  globalThis.document = { querySelector: () => null };
  await client.refresh();
  await client.click({ dataset: { action: 'fr-calendar' } });
  const previous = client.click({ dataset: { action: 'fr-calendar-prev' } });
  requests.get('/api/reviews/daily/dates?start_date=2026-09-28&end_date=2026-11-01')({ dates: ['2026-10-29'] });
  await previous;
  requests.get('/api/reviews/daily/dates?start_date=2026-10-26&end_date=2026-12-06')({ dates: ['2026-10-31'] });
  await Promise.resolve();
  assert.match(client.view(), /aria-label="2026-10-29，有日报"/);
  assert.doesNotMatch(client.view(), /aria-label="2026-10-31，有日报"/);
});

test('Weekly rows select Monday starts across months and years and end the current week today', () => {
  const html = reviewCalendar('weekly', reviewRange('weekly', 0, now, now), '2026-11-01', now);
  const weeks = options(html);
  assert.equal(weeks.length, 6);
  assert.match(weeks[0], /data-value="2026-10-26"/);
  assert.match(weeks[1], /aria-label="2026-11-02 至 2026-11-05"/);
  assert.match(weeks[2], /disabled/);
  const january = reviewCalendar('weekly', reviewRange('weekly', 0, now, now), '2027-01-01', now);
  assert.match(options(january)[0], /data-value="2026-12-28"/);
});

test('The monthly calendar selects month starts within the browsed year', () => {
  const html = reviewCalendar('monthly', reviewRange('monthly', 0, now, now), '2026-11-01', now);
  const months = options(html);
  assert.equal(months.length, 12);
  assert.match(months[10], /data-value="2026-11-01"/);
  assert.match(months[10], /aria-pressed="true"/);
  assert.match(months[11], /disabled/);
  const previous = options(reviewCalendar('monthly', reviewRange('monthly', 0, now, now), '2025-11-01', now));
  assert.match(previous[11], /data-value="2025-12-01"/);
  assert.ok(previous.every((month) => !month.includes('disabled')));
});