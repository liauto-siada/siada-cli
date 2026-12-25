import test from 'node:test';
import assert from 'node:assert/strict';
import { createUserMessages } from '../public/user-messages.js';

const readAll = { dataset: { action: 'jm-read-all' } };

function inbox(request, filter = 'all') {
  return createUserMessages({
    request, route: () => ['messages', filter], enabled: () => true,
    updateBadge() {}, render() {}, notify() {},
  });
}

test('read all collects every unread page before marking distinct messages', async () => {
  const writes = [];
  const row = id => ({ id, read_status: 0 });
  const client = inbox(async (url, method) => {
    if (url.endsWith('unread-count')) return { unread_count: writes.length ? 0 : 2 };
    if (method === 'PUT') {
      writes.push(url);
      return { read_status: 1 };
    }
    if (url.includes('limit=100')) {
      assert.equal(writes.length, 0);
      assert.match(url, /filter=unread/);
      return url.includes('cursor=a%2Bb') ? { items: [row(2), row(1)] } : { items: [row(2)], next_cursor: 'a+b' };
    }
    return { items: writes.length ? [] : [row(2)] };
  }, 'unread');
  await client.refresh();
  assert.match(client.view(), /aria-label="全部标为已读"/);
  await Promise.all([client.click(readAll), client.click(readAll)]);
  assert.deepEqual(writes, ['/api/journal/messages/2/read', '/api/journal/messages/1/read']);
  assert.equal(client.unreadCount(), 0);
  assert.match(client.view(), /消息已全部读完/);
  assert.match(client.view(), /data-action="jm-read-all"[^>]*disabled/);
});

test('failed writes leave unread messages visible and report a retry', async () => {
  const row = { id: 1, read_status: 0 };
  const client = inbox(async (url, method) => {
    if (method === 'PUT') return { read_status: 0 };
    if (url.endsWith('unread-count')) return { unread_count: 1 };
    return { items: [row] };
  });
  await assert.rejects(client.click(readAll), /1 条消息未能标为已读/);
  assert.match(client.view(), /is-unread/);
  assert.equal(client.unreadCount(), 1);
});

test('account reset discards late inbox pages without writes', async () => {
  const page = Promise.withResolvers();
  const calls = [];
  const client = inbox(url => { calls.push(url); return page.promise; });
  const pending = client.click(readAll);
  client.reset();
  page.resolve({ items: [{ id: 1, read_status: 0 }] });
  await pending;
  assert.equal(calls.length, 1);
});