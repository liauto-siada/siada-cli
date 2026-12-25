import { STORAGE_KEY, CATEGORIES, localDate, shiftDay, shiftWorkspaceDates } from './data.js';
import { migrateLegacyContent, migrateWorkspaceContent } from './legacy-content.js';

export function storageKey(seed) {
  return seed.datasetId === 'siada-personal-space' ? STORAGE_KEY : `${STORAGE_KEY}:${encodeURIComponent(seed.datasetId)}`;
}

export function loadState(seed, { fresh = false } = {}) {
  if (!seed) throw new Error('A validated workspace is required before loading local state.');
  let stored;
  let saved;
  try {
    if (!fresh) stored = localStorage.getItem(storageKey(seed));
  } catch {
    // The loaded workspace remains usable when browser storage is unavailable.
  }
  if (stored) {
    try { saved = JSON.parse(stored); }
    catch { throw new Error('Saved workspace data cannot be read.'); }
  }
  const initial = structuredClone(seed);
  delete initial.reflections;
  delete initial.reviewCarry;
  delete initial.insights;
  if (seed.formal) {
    const drafts = saved?.journalNotebook || { draft: '', drafts: {}, activeEntryId: '' };
    initial.journalNotebook = drafts;
    initial.pendingCapture = saved?.pendingCapture;
    initial.recordingDrafts = { ...saved?.recordingDrafts, ...Object.fromEntries((saved?.entries || [])
      .filter((entry) => entry.recording?.draft).map((entry) => [entry.recording.id, entry.recording.draft])) };
    initial.entries.forEach((entry) => {
      const previous = saved?.entries?.find((item) => item.id === entry.id);
      if (entry.recording && previous?.recording?.id === entry.recording.id) {
        entry.recording.draft = previous.recording.draft || '';
      }
    });
    return initial;
  }
  // Retired proposal state must not return through an older workspace snapshot.
  delete initial.suggestions;
  delete initial.preferences;
  const compatible = [1, 2, 3, 4, 5].includes(saved?.version)
      && (!saved.datasetId || saved.datasetId === seed.datasetId)
      && ['entries', 'goals', 'actions'].every((key) => Array.isArray(saved[key]))
      && saved.goals.every((goal) => Array.isArray(goal.sourceIds))
      && saved.entries.every((entry) => typeof entry.content === 'string' && typeof entry.id === 'string');
  if (saved && !compatible) throw new Error('Saved workspace data is not supported.');
  if (compatible) {
    if (initial.sampleDate) {
      const anchor = initial.entries.find((entry) => localDate(entry.occurredAt) === initial.sampleDate
        && saved.entries.some((previous) => previous.id === entry.id));
      const oldDate = saved.sampleDate || (anchor && localDate(saved.entries.find((entry) => entry.id === anchor.id).occurredAt));
      if (oldDate && oldDate !== initial.sampleDate) {
        const offset = Math.round((Date.parse(`${oldDate}T12:00:00Z`) - Date.parse(`${initial.sampleDate}T12:00:00Z`)) / 86400000);
        shiftWorkspaceDates(initial, offset);
        initial.sampleDate = oldDate;
      }
    }
    initial.baseline = baselineFor(initial);
    flattenGoals(saved);
    migrateCardState(saved, initial);
    migrateWorkspaceContent(saved);
    for (const name of ['entries', 'goals', 'actions']) {
      initial[name] = reconcileCollection(initial[name], saved[name], saved.baseline?.[name], name);
    }
    initial.reviewCards = [
      ...initial.reviewCards,
      ...(saved.reviewCards || []).filter((card) => !initial.reviewCards.some((item) => item.id === card.id)),
    ];
    initial.reviewEdits = saved.reviewEdits || {};
    initial.reviewProseEdits = saved.reviewProseEdits || {};
    if (saved.journalChat) initial.journalChat = structuredClone(saved.journalChat);
    if (saved.journalNotebook) initial.journalNotebook = structuredClone(saved.journalNotebook);
    if (saved.conversations) initial.conversations = structuredClone(saved.conversations);
    initial.entries.forEach((entry) => { entry.important ??= false; entry.whyImportant ??= ''; });
    // Retired per-goal display fields must not return through older workspace snapshots.
    initial.goals.forEach((goal) => { delete goal.tone; delete goal.icon; });
  }
  initial.baseline ??= baselineFor(initial);
  delete initial.baseline.suggestions;
  flattenGoals(initial);
  initial.version = 5;
  return syncGoalStatuses(initial);
}

function baselineFor(seed) {
  return Object.fromEntries(['entries', 'goals', 'actions']
    .map((name) => [name, structuredClone(seed[name])]));
}

function reconcileCollection(incoming, saved, baseline, name) {
  const fresh = new Map(incoming.map((item) => [item.id, item]));
  const original = new Map((baseline || []).map((item) => [item.id, item]));
  const result = saved.map((item) => {
    const next = fresh.get(item.id);
    if (!next) return item;
    const previous = original.get(item.id);
    if (!previous) return { ...structuredClone(next), ...item };
    const merged = structuredClone(next);
    for (const [key, value] of Object.entries(item)) {
      const originalRecord = name === 'entries' && ['content', 'occurredAt', 'recordedAt', 'source'].includes(key);
      if (originalRecord || JSON.stringify(value) !== JSON.stringify(previous[key])) merged[key] = value;
    }
    return merged;
  });
  const savedIds = new Set(saved.map((item) => item.id));
  return [...result, ...incoming.filter((item) => !savedIds.has(item.id) && !original.has(item.id)).map((item) => structuredClone(item))];
}

function migrateCardState(state, seed) {
  const legacy = state.reviewHighlights || [];
  state.reviewEdits ??= {};
  for (const [key, edit] of Object.entries(state.reviewEdits)) {
    delete edit.status;
    delete edit.confirmedAt;
    if (edit.content) continue;
    const separator = key.indexOf('|');
    const id = key.slice(separator + 1);
    const period = key.split(':')[0];
    const oldCard = legacy.find((item) => item.id === id);
    const current = seed.reviewCards.find((item) => item.id === id);
    const action = id.startsWith('action:') && state.actions.find((item) => item.id === id.slice(7));
    const entry = state.entries.find((item) => item.id === (oldCard?.anchorId || current?.anchorId
      || action?.evidenceId || (id.startsWith('entry:') ? id.slice(6) : '')));
    let content;
    if (oldCard?.versions[period]) {
      content = migrateLegacyContent({ ...oldCard.versions[period], ...edit }, oldCard.sourceIds, oldCard.anchorId);
    } else if (Object.hasOwn(edit, 'event')) {
      const sourceIds = current?.sourceIds || (entry ? [entry.id] : []);
      content = migrateLegacyContent(edit, sourceIds, entry?.id, !current);
    } else {
      const base = current?.versions[period] || (entry ? entry.content : action ? `你完成了「${action.title}」。` : null);
      if (!base) continue;
      content = edit.title ? `## ${edit.title}\n\n${base}` : base;
    }
    state.reviewEdits[key] = {
      content, baseRevision: current?.revision || 1,
      savedAt: edit.savedAt,
    };
  }
  state.reviewCards ??= legacy.map((card) => ({
    id: card.id, anchorId: card.anchorId, revision: 1,
    sourceIds: card.sourceIds,
    topic: card.topic, category: card.category, kind: card.kind, priority: card.priority,
    versions: Object.fromEntries(Object.entries(card.versions).map(([period, content]) =>
      [period, migrateLegacyContent(content, card.sourceIds, card.anchorId)])),
  }));
  delete state.reviewHighlights;
  state.version = 4;
}

function flattenGoals(state) {
  // Keep user actions and their goal ownership when removing retired hierarchy fields.
  for (const collection of [state, state.baseline].filter(Boolean)) {
    collection.goals?.forEach((goal) => { delete goal.stages; delete goal.milestones; });
    collection.actions?.forEach((action) => { delete action.stage; delete action.milestoneId; });
  }
}

export function persistState(state) {
  try {
    if (state.formal) {
      const drafts = { ...state.recordingDrafts };
      state.entries.forEach((entry) => {
        if (!entry.recording) return;
        if (entry.recording.draft) drafts[entry.recording.id] = entry.recording.draft;
        else delete drafts[entry.recording.id];
      });
      state.recordingDrafts = drafts;
      localStorage.setItem(storageKey(state), JSON.stringify({
        version: 4, datasetId: state.datasetId, journalNotebook: state.journalNotebook,
        pendingCapture: state.pendingCapture, recordingDrafts: drafts,
      }));
      return true;
    }
    syncGoalStatuses(state);
    localStorage.setItem(storageKey(state), JSON.stringify(state));
    return true;
  } catch {
    return false;
  }
}

export function makeId(prefix) {
  return `${prefix}-${crypto.randomUUID()}`;
}

export function goalProgress(state, goal) {
  const actions = state.actions.filter((action) => action.goalId === goal.id);
  const completed = actions.filter((action) => action.status === 'done').length;
  return { total: actions.length, completed, done: actions.length > 0 && completed === actions.length };
}

function syncGoalStatuses(state) {
  state.goals.forEach((goal) => {
    const done = goalProgress(state, goal).done;
    if (done) goal.status = 'completed';
    else if (goal.status === 'completed') goal.status = 'active';
  });
  return state;
}

export function goalEvidence(state, goalId) {
  const actionEvidence = new Set(state.actions
    .filter((action) => action.goalId === goalId && action.status === 'done')
    .map((action) => action.evidenceId));
  return state.entries
    .filter((entry) => entry.goalId === goalId && (entry.kind === '进展' || actionEvidence.has(entry.id)))
    .sort((a, b) => b.occurredAt.localeCompare(a.occurredAt));
}

export function nextAction(state, goal) {
  return state.actions.find((action) => action.goalId === goal.id
    && action.status !== 'done');
}

export function addEntry(state, {
  content, kind = '随记', category = '', goalId = null, occurredAt, source = '本人记录',
  important = false, whyImportant = '',
}) {
  const now = new Date().toISOString();
  const entry = {
    id: makeId('e'), content: content.trim().slice(0, 100000),
    kind, category: CATEGORIES.includes(category) ? category : '', goalId: goalId || null, source,
    important: Boolean(important), whyImportant: whyImportant.trim().slice(0, 2000),
    occurredAt: occurredAt || now, recordedAt: now, derived: null,
  };
  state.entries.unshift(entry);
  return entry;
}

export function enrichEntryTopics(state, entryId) {
  const entry = state.entries.find((item) => item.id === entryId);
  if (!entry || entry.derived) return false;
  const routes = state.simulation?.topicRoutes || [];
  const match = routes.find((route) => new RegExp(route.pattern).test(entry.content));
  entry.derived = { summary: '', tags: match ? [match.tag] : [] };
  if (match && !entry.category) entry.category = match.category;
  return true;
}

export function addAction(state, goalId, { title, description, hours, scheduledAt }) {
  const goal = state.goals.find((item) => item.id === goalId);
  if (!goal || !title.trim()) return null;
  const action = {
    id: makeId('a'), goalId, title: title.trim().slice(0, 160),
    description: description.trim().slice(0, 2000) || '先完成这一个小动作，留下一点看得见的变化。',
    hours, scheduledAt, status: 'todo', sourceIds: [...goal.sourceIds],
  };
  action.plan = ['把这一步需要的东西放在眼前。', action.description, '完成之后，可以留下一条具体的进展证据。'];
  state.actions.push(action);
  if (goal.status === 'idea') goal.status = 'active';
  syncGoalStatuses(state);
  return action;
}

export function setActionCompleted(state, actionId, completed) {
  const action = state.actions.find((item) => item.id === actionId);
  const goal = state.goals.find((item) => item.id === action?.goalId);
  if (!action || !goal) return null;
  if ((action.status === 'done') === completed) return action;
  action.status = completed ? 'done' : 'todo';
  if (completed) action.completedAt = new Date().toISOString();
  else delete action.completedAt;
  syncGoalStatuses(state);
  return action;
}

export function completeAction(state, actionId, content) {
  const action = state.actions.find((item) => item.id === actionId);
  const goal = state.goals.find((item) => item.id === action?.goalId);
  if (!action || !goal || !content.trim()) return null;
  const evidence = addEntry(state, {
    content, kind: '进展', category: goal.category, goalId: goal.id, source: '行动记录',
  });
  evidence.derived = { summary: action.title, tags: ['进展证据'] };
  action.evidenceId = evidence.id;
  setActionCompleted(state, actionId, true);
  return evidence;
}

export function reviewRange(period, offset = 0, value = new Date(), now = new Date()) {
  const base = new Date(value);
  base.setHours(12, 0, 0, 0);
  const today = localDate(now);
  if (period === 'daily') {
    base.setDate(base.getDate() + offset);
    const day = localDate(base);
    return { start: day, end: day, key: `daily:${day}`, title: formatRangeDay(base) };
  }
  if (period === 'monthly') {
    base.setDate(1);
    base.setMonth(base.getMonth() + offset);
    const end = new Date(base.getFullYear(), base.getMonth() + 1, 0, 12);
    const current = localDate(base) <= today && today <= localDate(end);
    if (current) end.setTime(new Date(`${today}T12:00:00`).getTime());
    return {
      start: localDate(base), end: localDate(end), key: `monthly:${localDate(base)}`,
      title: current
        ? `${base.getMonth() + 1} 月 ${base.getDate()} 日 — ${end.getMonth() + 1} 月 ${end.getDate()} 日`
        : `${base.getFullYear()} 年 ${base.getMonth() + 1} 月`,
    };
  }
  base.setDate(base.getDate() - (base.getDay() + 6) % 7 + offset * 7);
  const end = new Date(base);
  end.setDate(end.getDate() + 6);
  if (localDate(base) <= today && today <= localDate(end)) {
    end.setTime(new Date(`${today}T12:00:00`).getTime());
  }
  return {
    start: localDate(base), end: localDate(end), key: `weekly:${localDate(base)}`,
    title: `${base.getMonth() + 1} 月 ${base.getDate()} 日 — ${end.getMonth() + 1} 月 ${end.getDate()} 日`,
  };
}

function formatRangeDay(date) {
  return new Intl.DateTimeFormat('zh-CN', { month: 'long', day: 'numeric', weekday: 'long' }).format(date);
}

export function inRange(value, range) {
  const day = localDate(value);
  return day >= range.start && day <= range.end;
}