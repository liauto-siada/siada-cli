import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import onboarding from './onboarding.cjs';

test('isolates accounts, serializes progress, and keeps previews in memory', async t => {
  const directory = await mkdtemp(path.join(tmpdir(), 'tour-'));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const store = onboarding(directory);
  const progress = { key: 'a', status: 'in_progress', lastStep: 2 };
  assert.equal((await store('a')).status, 'new');
  await store('a', progress);
  assert.equal((await onboarding(directory)('a')).lastStep, 2);
  await assert.rejects(store('b', progress));
  assert.equal((await store('b')).status, 'new');
  await Promise.all([store('a', progress), store('a', { ...progress, status: 'completed', lastStep: 5 }),
    store('b', { ...progress, key: 'b', status: 'skipped' })]);
  const preview = onboarding(directory, true);
  assert.equal((await preview('a')).status, 'new');
  await preview('a', progress);
  assert.equal((await preview('a')).status, 'in_progress');
  assert.equal((await store('a')).status, 'completed');
  assert.equal((await store('b')).status, 'skipped');
});