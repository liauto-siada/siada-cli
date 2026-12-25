import test from 'node:test';
import assert from 'node:assert/strict';
import { createInitialState, useStorage } from './fixtures.js';
import {
  loadState, goalProgress, persistState, reviewRange, storageKey,
} from '../public/state.js';


test('Current review periods end today while historical and next periods retain calendar boundaries', () => {
  const now = new Date('2026-11-05T12:00:00');
  for (const [kind, start] of [['daily', '2026-11-05'], ['weekly', '2026-11-02'], ['monthly', '2026-11-01']]) {
    const current = reviewRange(kind, 0, now, now);
    assert.equal(current.start, start);
    assert.equal(current.end, '2026-11-05');
    assert.equal(reviewRange(kind, 0, `${start}T12:00:00`, now).end, current.end);
  }
  assert.equal(reviewRange('weekly', 0, now, now).title, '11 月 2 日 — 11 月 5 日');
  assert.equal(reviewRange('monthly', 0, now, now).title, '11 月 1 日 — 11 月 5 日');
  assert.equal(reviewRange('weekly', -1, now, now).end, '2026-11-01');
  assert.equal(reviewRange('monthly', -1, now, now).end, '2026-10-31');
  assert.equal(reviewRange('weekly', 1, now, now).start, '2026-11-09');
  assert.equal(reviewRange('monthly', 1, now, now).start, '2026-12-01');
  const first = new Date('2026-06-01T12:00:00');
  assert.equal(reviewRange('weekly', 0, first, first).end, '2026-06-01');
  assert.equal(reviewRange('monthly', 0, first, first).end, '2026-06-01');
  const crossYear = new Date('2027-01-01T12:00:00');
  assert.equal(reviewRange('weekly', 0, crossYear, crossYear).start, '2026-12-28');
  assert.equal(reviewRange('weekly', 0, crossYear, crossYear).end, '2027-01-01');
});

test('Older proposal state is discarded on reload while applied relationships, records, edits, and drafts survive', (t) => {
  const state = createInitialState();
  state.version = 3;
  const goal = state.goals[0];
  goal.title = '保留已经建立的目标';
  goal.why = '来自我的选择';
  goal.sourceIds = ['e-outdoor-one'];
  state.entries.find((entry) => entry.id === 'e-outdoor-one').goalId = goal.id;
  state.journalNotebook = { draft: '未发送的笔记', drafts: {}, activeEntryId: '' };
  state.reviewEdits = {
    'daily:2026-10-21|r-listening': {
      content: '# 用户校正',
      baseRevision: 1, status: 'corrected',
    },
  };
  state.suggestions = [{ id: 'legacy-proposal', status: 'accepted', acceptedGoalId: goal.id }];
  state.preferences = { quiet: false };
  state.baseline.suggestions = structuredClone(state.suggestions);
  const storage = useStorage(t, state);
  const restored = loadState(createInitialState());
  assert.equal(restored.version, 5);
  assert.ok(!Object.hasOwn(restored, 'suggestions'));
  assert.ok(!Object.hasOwn(restored, 'preferences'));
  assert.ok(!Object.hasOwn(restored.baseline, 'suggestions'));
  assert.deepEqual(restored.entries, state.entries);
  assert.deepEqual(restored.goals.find((item) => item.id === goal.id), goal);
  assert.deepEqual(restored.journalNotebook, state.journalNotebook);
  const expectedEdits = structuredClone(state.reviewEdits);
  for (const edit of Object.values(expectedEdits)) delete edit.status;
  assert.deepEqual(restored.reviewEdits, expectedEdits);
  assert.equal(persistState(restored), true);
  assert.ok(!Object.hasOwn(JSON.parse(storage.get(storageKey(restored))), 'suggestions'));
});

test('Changing task membership and saving recomputes the goal without a stale completion flag', (t) => {
  useStorage(t);
  const state = createInitialState();
  const goal = state.goals.find((item) => item.id === 'g-share');
  const action = state.actions.find((item) => item.goalId === goal.id);
  const otherGoal = state.goals.find((item) => item.id === 'g-conversation');
  action.goalId = otherGoal.id;
  assert.equal(persistState(state), true);
  const reloaded = loadState(createInitialState());
  const loadedGoal = reloaded.goals.find((item) => item.id === goal.id);
  assert.equal(loadedGoal.status, 'active', 'The vacated goal is empty and incomplete');
  assert.equal(goalProgress(reloaded, otherGoal).done, true);
  reloaded.actions = reloaded.actions.filter((item) => item.id !== action.id);
  assert.equal(persistState(reloaded), true);
  assert.equal(goalProgress(loadState(createInitialState()), otherGoal).done, false, 'Deleting the last task never auto-completes an empty goal');
});

test('Existing sessions migrate task relationships and recalculate completion without losing user content', (t) => {
  const state = createInitialState();
  const goal = state.goals.find((item) => item.id === 'g-gathering');
  goal.title = '我调整过的目标';
  state.entries[0].content = '我在原来的 demo 中记录的想法。';
  state.goals.forEach((item) => {
    item.stages = [{ title: '无待办的旧占位阶段', done: true }];
    state.actions.filter((action) => action.goalId === item.id).forEach((action) => {
      action.stage = 1;
    });
  });
  state.version = 1;
  useStorage(t, state);
  const migrated = loadState(createInitialState());
  const migratedGoal = migrated.goals.find((item) => item.id === goal.id);
  assert.equal(migrated.version, 5);
  assert.equal(migrated.entries[0].content, '我在原来的 demo 中记录的想法。');
  assert.equal(migratedGoal.title, '我调整过的目标');
  assert.ok(!Object.hasOwn(migratedGoal, 'stages'));
  assert.deepEqual(goalProgress(migrated, migratedGoal), { total: 10, completed: 2, done: false });
  assert.ok(migrated.actions.every((action) => !Object.hasOwn(action, 'stage')));
  assert.equal(migrated.actions.length, state.actions.length);
  persistState(migrated);
  assert.equal(loadState(createInitialState()).actions.length, migrated.actions.length, 'Migration does not duplicate example tasks');
});
