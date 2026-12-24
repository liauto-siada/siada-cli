import type { Message } from '../../../types/index.js';
import type { DiffCommit, DiffFileSummary, DiffViewState } from '../types.js';

export interface CommandResult {
  commandId: string;
  requestId?: string;
  command: string;
  content: string;
  error?: boolean;
  queueId?: string;
  files?: DiffFileSummary[];
  commits?: DiffCommit[];
}

/** One lazily fetched /diff file patch. */
export interface DiffFileResult {
  requestId?: string;
  path?: string;
  commit?: string;
  content?: string;
  error?: boolean;
}

/** Changed files of one selected commit. */
export interface CommitFilesResult {
  requestId?: string;
  commit?: string;
  files?: DiffFileSummary[];
  error?: boolean;
  message?: string;
}

/** One working-tree patch refreshed by the filesystem watcher. */
export interface DiffRefreshPatch {
  path?: string;
  content?: string;
  error?: boolean;
}

/** A debounced working-tree snapshot pushed by the watcher. */
export interface DiffRefreshResult {
  requestId?: string;
  files?: DiffFileSummary[];
  commits?: DiffCommit[];
  patches?: DiffRefreshPatch[];
  error?: boolean;
  message?: string;
}

/** Append query output without touching the active model's streaming state. */
export function appendCommandResult(messages: Message[], result: CommandResult): Message[] {
  if (!result || result.command === 'diff' || typeof result.commandId !== 'string' || typeof result.content !== 'string') {
    return messages;
  }
  const id = `command_${result.commandId}`;
  if (messages.some(message => message.id === id)) return messages;
  return [...messages, {
    id, type: result.error ? 'error' : 'agent', content: result.content,
    timestamp: new Date().toISOString(), author: 'Siada',
    metadata: {
      subtype: 'slash_command_result', isStreaming: false, streamEnd: true,
      command: result.command, commandId: result.commandId,
    },
  }];
}

function normalizeDiffFiles(value: unknown): DiffFileSummary[] | null {
  if (!Array.isArray(value)) return null;
  const files: DiffFileSummary[] = [];
  for (const entry of value) {
    if (!entry || typeof entry !== 'object') continue;
    const raw = entry as Record<string, unknown>;
    if (typeof raw.path !== 'string' || !raw.path) continue;
    const status = raw.status === 'A' || raw.status === 'D' || raw.status === 'R'
      ? raw.status : 'M';
    const additions = typeof raw.additions === 'number' && raw.additions > 0
      ? Math.floor(raw.additions) : 0;
    const deletions = typeof raw.deletions === 'number' && raw.deletions > 0
      ? Math.floor(raw.deletions) : 0;
    files.push({
      path: raw.path,
      ...(typeof raw.oldPath === 'string' && raw.oldPath ? { oldPath: raw.oldPath } : {}),
      status,
      additions,
      deletions,
      binary: raw.binary === true,
    });
  }
  return files;
}

function normalizeCommits(value: unknown): DiffCommit[] {
  if (!Array.isArray(value)) return [];
  const commits: DiffCommit[] = [];
  for (const entry of value) {
    if (!entry || typeof entry !== 'object') continue;
    const raw = entry as Record<string, unknown>;
    if (typeof raw.hash !== 'string' || !raw.hash) continue;
    commits.push({
      hash: raw.hash,
      shortHash: typeof raw.shortHash === 'string' && raw.shortHash ? raw.shortHash : raw.hash.slice(0, 7),
      parents: Array.isArray(raw.parents) ? raw.parents.filter((item): item is string => typeof item === 'string') : [],
      author: typeof raw.author === 'string' ? raw.author : '',
      authorTime: typeof raw.authorTime === 'number' ? raw.authorTime : 0,
      subject: typeof raw.subject === 'string' ? raw.subject : '',
      refs: typeof raw.refs === 'string' ? raw.refs : '',
    });
  }
  return commits;
}

/** A dismissed, replaced, or completed diff query cannot be reopened by a reply. */
export function resolveDiffResult(view: DiffViewState | null, result: CommandResult): DiffViewState | null {
  if (!view || view.content !== null || view.files !== null || result?.command !== 'diff' ||
      result.requestId !== view.requestId || typeof result.commandId !== 'string') return view;
  const files = normalizeDiffFiles(result.files);
  if (files !== null) {
    return {
      ...view, files, content: null, patches: {}, expanded: [], error: false,
      commits: normalizeCommits(result.commits), scope: 'working', commitFiles: {},
    };
  }
  if (typeof result.content !== 'string') return view;
  return { ...view, content: result.content, error: result.error === true };
}

/** Only the still-open, still-expanded query and scope can accept a file patch. */
export function resolveDiffFileResult(
  view: DiffViewState | null, result: DiffFileResult,
): DiffViewState | null {
  if (!view || !view.files || !result || result.requestId !== view.requestId) return view;
  const path = result.path;
  const scope = typeof result.commit === 'string' && result.commit ? result.commit : 'working';
  const key = `${scope}:${path}`;
  if (typeof path !== 'string' || !view.expanded.includes(key)) return view;
  return {
    ...view,
    patches: {
      ...view.patches,
      [key]: {
        loading: false,
        content: typeof result.content === 'string' ? result.content : '',
        error: result.error === true,
      },
    },
  };
}

/** Cache one commit's changed files; the view selects it lazily. */
export function resolveCommitFilesResult(
  view: DiffViewState | null, result: CommitFilesResult,
): DiffViewState | null {
  if (!view || !result || result.requestId !== view.requestId) return view;
  const commit = result.commit;
  if (typeof commit !== 'string' || !commit) return view;
  const files = normalizeDiffFiles(result.files);
  const state = files !== null && result.error !== true
    ? files
    : { error: typeof result.message === 'string' && result.message
        ? result.message : 'Unable to read this commit.' };
  return { ...view, commitFiles: { ...view.commitFiles, [commit]: state } };
}

/**
 * Apply a watcher snapshot without disturbing expansion, selection, or the
 * commit scope. Open working-tree patches are replaced in place; removed files
 * are dropped from both the expansion list and the patch cache.
 */
export function resolveDiffRefreshResult(
  view: DiffViewState | null, result: DiffRefreshResult,
): DiffViewState | null {
  if (!view || view.scope !== 'working' || !result ||
      result.requestId !== view.requestId || result.error === true) {
    return view;
  }
  const files = normalizeDiffFiles(result.files);
  if (files === null) return view;

  const fileByPath = new Map(files.map(file => [file.path, file]));
  const validKeys = new Set(files.map(file => `working:${file.path}`));
  const expanded = view.expanded.filter(key => !key.startsWith('working:') || validKeys.has(key));
  const patches = { ...view.patches };
  for (const key of Object.keys(patches)) {
    if (!key.startsWith('working:')) continue;
    // A collapsed patch is a cache, not visible state. Drop it on every
    // snapshot so re-expanding fetches the latest content instead of showing
    // a patch captured before the file changed.
    if (!validKeys.has(key) || !expanded.includes(key)) delete patches[key];
  }

  for (const patch of Array.isArray(result.patches) ? result.patches : []) {
    if (!patch || typeof patch.path !== 'string' || !patch.path) continue;
    const file = fileByPath.get(patch.path);
    if (!file) continue;
    const key = `working:${patch.path}`;
    if (!expanded.includes(key)) continue;
    if (file.binary) {
      delete patches[key];
      continue;
    }
    patches[key] = {
      loading: false,
      content: typeof patch.content === 'string' ? patch.content : '',
      error: patch.error === true,
    };
  }

  return {
    ...view,
    files,
    commits: result.commits === undefined ? view.commits : normalizeCommits(result.commits),
    content: null,
    expanded,
    patches,
    error: false,
  };
}