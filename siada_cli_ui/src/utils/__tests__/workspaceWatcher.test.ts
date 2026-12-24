import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { FSWatcher } from 'node:fs';

const watch = vi.hoisted(() => vi.fn());
vi.mock('node:fs', () => ({ watch }));

import { createWorkspaceWatcher } from '../workspaceWatcher.js';

type WatchCallback = (event: string, filename: string | Buffer | null) => void;

function installWatcher() {
  const callbacks: WatchCallback[] = [];
  const close = vi.fn();
  const on = vi.fn();
  watch.mockImplementation((_path: string, _options: unknown, callback: WatchCallback) => {
    callbacks.push(callback);
    return { on, close } as unknown as FSWatcher;
  });
  return { callbacks, close, on };
}

beforeEach(() => {
  vi.useFakeTimers();
  watch.mockReset();
});

afterEach(() => {
  vi.useRealTimers();
});

describe('workspace watcher', () => {
  it('debounces bursts into one refresh', () => {
    const { callbacks, close, on } = installWatcher();
    const onChange = vi.fn();
    const dispose = createWorkspaceWatcher({
      workspace: '/repo', onChange, immediate: false,
    });

    expect(watch).toHaveBeenCalledWith('/repo', { recursive: true }, expect.any(Function));
    expect(on).toHaveBeenCalledWith('error', expect.any(Function));

    callbacks[0]('change', 'src/a.ts');
    callbacks[0]('change', 'src/b.ts');
    vi.advanceTimersByTime(299);
    expect(onChange).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1);
    expect(onChange).toHaveBeenCalledTimes(1);

    dispose();
    expect(close).toHaveBeenCalledOnce();
  });

  it('respects the cooldown between snapshots', () => {
    const { callbacks } = installWatcher();
    const onChange = vi.fn();
    createWorkspaceWatcher({ workspace: '/repo', onChange, immediate: false });

    callbacks[0]('change', 'src/a.ts');
    vi.advanceTimersByTime(300);
    expect(onChange).toHaveBeenCalledTimes(1);

    callbacks[0]('change', 'src/b.ts');
    vi.advanceTimersByTime(300);
    expect(onChange).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(400);
    expect(onChange).toHaveBeenCalledTimes(2);
  });

  it('ignores dependency and git object noise but watches index and refs', () => {
    const { callbacks } = installWatcher();
    const onChange = vi.fn();
    createWorkspaceWatcher({ workspace: '/repo', onChange, immediate: false });

    callbacks[0]('change', 'node_modules/pkg/index.js');
    callbacks[0]('change', '.git/objects/ab/cdef');
    vi.advanceTimersByTime(1000);
    expect(onChange).not.toHaveBeenCalled();

    callbacks[0]('change', '.git/index');
    vi.advanceTimersByTime(300);
    expect(onChange).toHaveBeenCalledTimes(1);

    callbacks[0]('change', '.git/refs/heads/main');
    vi.advanceTimersByTime(700);
    expect(onChange).toHaveBeenCalledTimes(2);
  });

  it('takes an immediate snapshot when requested', () => {
    installWatcher();
    const onChange = vi.fn();
    createWorkspaceWatcher({ workspace: '/repo', onChange });
    vi.advanceTimersByTime(300);
    expect(onChange).toHaveBeenCalledOnce();
  });

  it('cancels a pending snapshot on dispose', () => {
    installWatcher();
    const onChange = vi.fn();
    const dispose = createWorkspaceWatcher({
      workspace: '/repo', onChange, immediate: false,
    });
    dispose();
    vi.advanceTimersByTime(1000);
    expect(onChange).not.toHaveBeenCalled();
  });

  it('degrades to a no-op when watch cannot start', () => {
    watch.mockImplementation(() => {
      throw new Error('unsupported');
    });
    const dispose = createWorkspaceWatcher({
      workspace: '/missing', onChange: vi.fn(),
    });
    expect(() => dispose()).not.toThrow();
  });
});
