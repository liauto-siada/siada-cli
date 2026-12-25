import test from 'node:test';
import assert from 'node:assert/strict';
import { prepareDialog } from '../public/dialogs.js';

function fixture(t) {
  const previous = { window: globalThis.window, document: globalThis.document };
  globalThis.window = new EventTarget();
  globalThis.document = { querySelector: () => null };
  t.after(() => Object.assign(globalThis, previous));
  const attributes = new Map();
  const trigger = {
    isConnected: true,
    closest: () => null,
    contains: target => trigger === target,
    hasAttribute: name => attributes.has(name),
    setAttribute: (name, value) => attributes.set(name, value),
    removeAttribute: name => attributes.delete(name),
  };
  return trigger;
}

test('a dialog opens once with its complete content after the query', async t => {
  const trigger = fixture(t);
  const query = Promise.withResolvers();
  const shown = [];
  const pending = prepareDialog(trigger, () => query.promise, value => shown.push(value), assert.fail);
  await prepareDialog(trigger, assert.fail, assert.fail, assert.fail);
  assert.equal(trigger.hasAttribute('aria-busy'), true);
  assert.deepEqual(shown, []);
  query.resolve('complete');
  await pending;
  assert.deepEqual(shown, ['complete']);
  assert.equal(trigger.hasAttribute('aria-busy'), false);
});

test('escape, navigation and outside clicks discard stale replies without cancelling a retry', async t => {
  const trigger = fixture(t);
  for (const event of [Object.assign(new Event('keydown'), { key: 'Escape' }), new Event('hashchange'), new Event('click')]) {
    const query = Promise.withResolvers();
    const pending = prepareDialog(trigger, () => query.promise, assert.fail, assert.fail);
    window.dispatchEvent(event);
    assert.equal(trigger.hasAttribute('aria-busy'), false);
    await pending;
    const retry = Promise.withResolvers();
    const next = prepareDialog(trigger, () => retry.promise, assert.fail, error => assert.equal(error.message, 'retry'));
    query.resolve('stale');
    await Promise.resolve();
    assert.equal(trigger.hasAttribute('aria-busy'), true);
    retry.reject(new Error('retry'));
    await next;
    assert.equal(trigger.hasAttribute('aria-busy'), false);
  }
});

test('a closed parent or removed trigger cannot reopen a dialog', async t => {
  const trigger = fixture(t);
  const parent = { open: true };
  trigger.closest = () => parent;
  const pending = prepareDialog(trigger, async () => 'ready', assert.fail, assert.fail);
  parent.open = false;
  await pending;
  parent.open = true;
  trigger.isConnected = false;
  await prepareDialog(trigger, async () => 'ready', assert.fail, assert.fail);
});