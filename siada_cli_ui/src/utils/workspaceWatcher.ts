import { watch, type FSWatcher } from 'node:fs';
import { resolve } from 'node:path';

const IGNORED_PARTS = new Set([
  '.git',
  'node_modules',
  '.venv',
  'venv',
  '__pycache__',
  '.pytest_cache',
  '.mypy_cache',
  '.ruff_cache',
  '.next',
  '.idea',
  '.vscode',
]);

export interface WorkspaceWatcherOptions {
  workspace: string;
  onChange: () => void;
  debounceMs?: number;
  cooldownMs?: number;
  immediate?: boolean;
}

function isIgnored(filename: string | Buffer | null | undefined): boolean {
  if (filename === null || filename === undefined) return false;
  const normalized = String(filename).replace(/\\/g, '/');
  const parts = normalized.split('/');
  const gitIndex = parts.indexOf('.git');
  if (gitIndex >= 0) {
    const tail = parts.slice(gitIndex + 1).join('/');
    // Index/HEAD/ref changes alter the unstaged diff or the history even
    // though the rest of .git is noise.
    return !(tail === 'index' || tail === 'HEAD' || tail === 'packed-refs' ||
      tail.startsWith('refs/'));
  }
  return parts.some(part => IGNORED_PARTS.has(part)) || parts.includes('.DS_Store');
}

/**
 * Watch a workspace and debounce filesystem bursts into one refresh.
 *
 * The watcher is intentionally short-lived: callers create it only while the
 * /diff pane is showing the working tree and dispose it when the pane closes
 * or switches to a commit snapshot.
 */
export function createWorkspaceWatcher({
  workspace,
  onChange,
  debounceMs = 300,
  cooldownMs = 700,
  immediate = true,
}: WorkspaceWatcherOptions): () => void {
  let watcher: FSWatcher | undefined;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let closed = false;
  let lastSent = 0;

  const dispatch = () => {
    if (closed) return;
    lastSent = Date.now();
    onChange();
  };

  const schedule = () => {
    if (closed) return;
    if (timer !== undefined) clearTimeout(timer);
    const delay = Math.max(debounceMs, cooldownMs - (Date.now() - lastSent));
    timer = setTimeout(() => {
      timer = undefined;
      dispatch();
    }, delay);
  };

  try {
    watcher = watch(resolve(workspace), { recursive: true }, (_event, filename) => {
      if (isIgnored(filename)) return;
      schedule();
    });
    watcher.on('error', () => {
      // A watcher error should not take down the diff pane. The pane remains
      // usable with its last snapshot; reopening it recreates the watcher.
    });
  } catch {
    return () => {};
  }

  if (immediate) schedule();
  return () => {
    closed = true;
    if (timer !== undefined) clearTimeout(timer);
    watcher?.close();
  };
}
