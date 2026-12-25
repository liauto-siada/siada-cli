import React from 'react';
import { EventEmitter } from 'node:events';
import { PassThrough } from 'node:stream';
import { render, Text } from '@jrichman/ink';
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  managedAgentMessages, useManagedAgents, type ManagedAgentSummary, type ManagedAgentView,
} from '../src/hooks/useManagedAgents.js';
import type { AgentControlOptions, SiadaACPClient } from '../src/acp/client.js';

vi.mock('../src/utils/logger.js', () => ({ logger: { warn: vi.fn() } }));

function view(id: string, sequence = 1): ManagedAgentView {
  return {
    agent_id: id, rootId: 'root', parentId: 'root', title: id, status: 'running',
    controlMode: 'parent', turn_id: 1, sequence,
    entries: [{ kind: 'message', text: `${id}:history:${sequence}` }],
  };
}

function pageView(sequence: number, start: number, ...texts: string[]): ManagedAgentView {
  return {
    ...view('a', sequence), historyBefore: start || null,
    entries: texts.map((text, offset) => ({
      historyIndex: start + offset, id: `message-${start + offset}`, kind: 'message', text,
    })),
  };
}

function deferred() {
  let resolve!: (value: ManagedAgentView) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<ManagedAgentView>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

function client() {
  const events = new EventEmitter();
  const requests: Array<{ agentId: string; response: ReturnType<typeof deferred>; options?: AgentControlOptions }> = [];
  return Object.assign(events, {
    adapter: new EventEmitter(),
    requests,
    controlAgent: vi.fn((params: Record<string, unknown>, options?: AgentControlOptions):
      Promise<ManagedAgentView | { agents: ManagedAgentSummary[] }> => {
      if (params.action === 'list') return Promise.resolve({ agents: [] });
      if (params.action !== 'resume') return Promise.resolve(view(String(params.agentId)));
      const response = deferred();
      requests.push({ agentId: String(params.agentId), response, options });
      return response.promise;
    }),
  });
}

let app: ReturnType<typeof render> | undefined;
let managed!: ReturnType<typeof useManagedAgents>;
function Harness({ source, rootId = 'root' }: { source: ReturnType<typeof client>; rootId?: string }) {
  managed = useManagedAgents(source as unknown as SiadaACPClient, rootId);
  return <Text>{managed.current?.entries.map(entry => entry.text).join(' ') ?? 'No received history'}</Text>;
}
async function mount(source: ReturnType<typeof client>) {
  app = render(<Harness source={source} />, {
    stdout: Object.assign(new PassThrough(), { columns: 100, rows: 24 }),
    stdin: new PassThrough(), patchConsole: false, exitOnCtrlC: false, maxFps: 0,
  });
  await vi.waitFor(() => expect(source.adapter.listenerCount('context/agentSnapshot')).toBe(1));
}
async function seed(source: ReturnType<typeof client>, id: string, sequence = 1) {
  source.adapter.emit('context/agentSnapshot', view(id, sequence));
  await vi.waitFor(() => expect(managed.agents.find(agent => agent.agent_id === id)?.sequence).toBe(sequence));
}
afterEach(() => { app?.unmount(); app?.cleanup(); app = undefined; });

describe('snapshot-first managed agent selection', () => {
  it('reloads the child roster after resume history and ignores the older startup roster', async () => {
    const source = client();
    let resolveStartup!: (result: { agents: ManagedAgentView[] }) => void;
    const startup = new Promise<{ agents: ManagedAgentView[] }>(resolve => { resolveStartup = resolve; });
    source.controlAgent
      .mockImplementationOnce(() => startup)
      .mockImplementationOnce(() => Promise.resolve({ agents: [view('restored')] }));
    await mount(source);
    await vi.waitFor(() => expect(source.controlAgent).toHaveBeenCalledTimes(1));
    source.adapter.emit('ui:loadHistory', { messages: [] });
    await vi.waitFor(() => expect(managed.agents.map(agent => agent.agent_id)).toEqual(['restored']));
    resolveStartup({ agents: [view('old-session-child')] });
    await new Promise(resolve => setTimeout(resolve, 20));
    expect(managed.agents.map(agent => agent.agent_id)).toEqual(['restored']);
    expect(managed.focusedId).toBeNull();
  });

  it('hides raw tool results while retaining calls, thinking, answers and errors', () => {
    const snapshot = view('a');
    snapshot.entries = [
      { kind: 'user', text: 'Inspect the project' },
      { kind: 'thinking', text: 'Checking the files', isComplete: false },
      { kind: 'tool_call', text: '`ls -la` executed successfully!' },
      { kind: 'tool_output', text: "(0, 'RAW_TOOL_RESULT\\nfile.txt')" },
      { kind: 'message', text: 'Project inspected' },
      { kind: 'error', text: 'Synthetic tool failure' },
    ];
    const messages = managedAgentMessages(snapshot);
    expect(messages.map(message => message.content)).toEqual([
      'Inspect the project', 'Checking the files', '`ls -la` executed successfully!',
      'Project inspected', 'Synthetic tool failure',
    ]);
    expect(messages[1].metadata?.isStreaming).toBe(true);
    expect(messages[2].metadata?.subtype).toBe('tool_use');
    expect(messages[3].id).toBe('a:4');
    expect(messages[4].type).toBe('error');
    expect(snapshot.entries[3].text).toContain('RAW_TOOL_RESULT');
  });

  it('refreshes roster metadata without replacing history or covering live entries', async () => {
    const source = client();
    await mount(source);
    await seed(source, 'a');
    await managed.select('a');

    const { entries: _entries, ...summary } = view('a', 5);
    source.controlAgent.mockResolvedValueOnce({
      agents: [{ ...summary, status: 'completed', pendingCount: 2 }],
    });
    await managed.refresh();
    await vi.waitFor(() => expect(managed.current?.status).toBe('completed'));
    expect(managed.current?.entries.map(entry => entry.text)).toEqual(['a:history:1']);

    source.adapter.emit('context/agentEntry', {
      rootId: 'root', agentId: 'a', sequence: 4,
      entry: { id: 'live', kind: 'message', text: 'Live message' },
    });
    source.requests[0].response.resolve(view('a', 2));
    await vi.waitFor(() => expect(managed.connection?.status).toBe('connected'));
    expect(managed.current?.entries.map(entry => entry.text)).toEqual(['a:history:2', 'Live message']);
    expect(managed.current?.status).toBe('completed');
    expect(managed.current?.pendingCount).toBe(2);
  });

  it('prepends an older page once and keeps it when live snapshots advance the latest page', async () => {
    const source = client();
    await mount(source);
    await managed.select('a');
    source.requests[0].response.resolve(pageView(10, 2, 'Recent', 'Latest'));
    await vi.waitFor(() => expect(managed.connection?.status).toBe('connected'));
    const response = deferred();
    source.controlAgent.mockImplementationOnce(() => response.promise);
    const pending = managed.loadOlder();
    const duplicate = managed.loadOlder();
    expect(source.controlAgent.mock.calls.filter(([params]) => params.action === 'history')).toEqual([
      [{ rootId: 'root', agentId: 'a', action: 'history', before: 2 }],
    ]);
    source.adapter.emit('context/agentSnapshot', pageView(11, 3, 'Latest', 'Live'));
    response.resolve(pageView(10, 0, 'First', 'Earlier'));
    await Promise.all([pending, duplicate]);
    await vi.waitFor(() => expect(managed.current?.historyBefore).toBeNull());
    source.adapter.emit('context/agentSnapshot', pageView(12, 1, 'Earlier', 'Recent', 'Latest', 'Live', 'New'));
    await vi.waitFor(() => expect(managed.current?.sequence).toBe(12));
    const history = managed.current!;
    expect(managedAgentMessages(history).map(message => message.content)).toEqual([
      'First', 'Earlier', 'Recent', 'Latest', 'Live', 'New',
    ]);
    expect(managedAgentMessages(history, false).map(message => message.content)).toEqual([
      'Recent', 'Latest', 'Live', 'New',
    ]);
    expect(history.historyBefore).toBeNull();
  });

  it('opens received history before a backend reply and blocks controls until confirmed', async () => {
    const source = client();
    await mount(source);
    await seed(source, 'a');
    await managed.select('a');
    await vi.waitFor(() => expect(managed.focusedId).toBe('a'));
    expect(managed.current?.entries[0].text).toBe('a:history:1');
    expect(managed.connection?.status).toBe('connecting');
    await expect(managed.perform('interrupt')).rejects.toThrow('not confirmed');
    expect(source.controlAgent.mock.calls.map(([params]) => params.action)).not.toContain('interrupt');
    source.requests[0].response.resolve(view('a', 2));
    await vi.waitFor(() => expect(managed.connection?.status).toBe('connected'));
    await managed.perform('interrupt');
    expect(source.controlAgent).toHaveBeenLastCalledWith({ rootId: 'root', agentId: 'a', action: 'interrupt' });
  });

  it('retains history after timeout and retries without discarding newer pushed snapshots', async () => {
    const source = client();
    await mount(source);
    await seed(source, 'a');
    await managed.select('a');
    source.requests[0].response.reject(new Error('Agent control response timed out'));
    await vi.waitFor(() => expect(managed.connection?.status).toBe('unconfirmed'));
    expect(managed.current?.entries[0].text).toBe('a:history:1');
    await seed(source, 'a', 5);
    expect(managed.connection?.status).toBe('unconfirmed');
    await managed.retry();
    await vi.waitFor(() => expect(managed.connection?.status).toBe('connecting'));
    source.requests[1].response.resolve(view('a', 2));
    await vi.waitFor(() => expect(managed.connection?.status).toBe('connected'));
    expect(managed.current?.sequence).toBe(5);
  });

  it('keeps the newer selection when an older agent replies or fails', async () => {
    const source = client();
    await mount(source);
    await seed(source, 'a');
    await seed(source, 'b');
    await managed.select('a');
    await managed.select('b');
    source.requests[0].response.resolve(view('a', 3));
    await vi.waitFor(() => expect(managed.agents.find(agent => agent.agent_id === 'a')?.sequence).toBe(3));
    expect(managed.focusedId).toBe('b');
    expect(managed.connection?.status).toBe('connecting');
    source.requests[1].response.reject(new Error('timeout'));
    await vi.waitFor(() => expect(managed.connection?.status).toBe('unconfirmed'));
    expect(managed.current?.agent_id).toBe('b');
  });

  it('does not accept an old confirmation after retrying the same agent', async () => {
    const source = client();
    await mount(source);
    await seed(source, 'a');
    await managed.select('a');
    await managed.retry();
    source.requests[0].response.resolve(view('a', 2));
    await vi.waitFor(() => expect(managed.current?.sequence).toBe(2));
    expect(managed.connection?.status).toBe('connecting');
    source.requests[1].response.reject(new Error('timeout'));
    await vi.waitFor(() => expect(managed.connection?.status).toBe('unconfirmed'));
  });

  it('keeps an uncached target pending rather than presenting root history or enabling controls', async () => {
    const source = client();
    await mount(source);
    await managed.select('uncached');
    await vi.waitFor(() => expect(managed.focusedId).toBe('uncached'));
    expect(managed.current).toBeUndefined();
    expect(managed.connection?.status).toBe('connecting');
    source.requests[0].response.reject(new Error('Unknown agent'));
    await vi.waitFor(() => expect(managed.connection?.status).toBe('unconfirmed'));
    expect(managed.current).toBeUndefined();
    await expect(managed.perform('input', { text: 'do work' })).rejects.toThrow('not confirmed');
  });

  it('rejects a response for a different agent', async () => {
    const source = client();
    await mount(source);
    await seed(source, 'a');
    await managed.select('a');
    source.requests[0].response.resolve(view('b'));
    await vi.waitFor(() => expect(managed.connection?.status).toBe('unconfirmed'));
    expect(managed.current?.agent_id).toBe('a');
  });

  it('invalidates live controls on disconnect and ignores replies from the old connection', async () => {
    const source = client();
    await mount(source);
    await seed(source, 'a');
    await managed.select('a');
    source.requests[0].response.resolve(view('a'));
    await vi.waitFor(() => expect(managed.connection?.status).toBe('connected'));
    await managed.retry();
    source.emit('disconnected');
    await vi.waitFor(() => expect(managed.connection?.status).toBe('unconfirmed'));
    source.requests[1].response.resolve(view('a', 2));
    await new Promise(resolve => setTimeout(resolve, 20));
    expect(managed.connection?.status).toBe('unconfirmed');
    expect(managed.current?.sequence).toBe(1);
    await expect(managed.perform('close')).rejects.toThrow('not confirmed');
  });

  it('ignores pending replies after returning to the root or changing root sessions', async () => {
    const source = client();
    await mount(source);
    await seed(source, 'a');
    await managed.select('a');
    await managed.select(null);
    source.requests[0].response.resolve(view('a', 2));
    await vi.waitFor(() => expect(managed.agents.find(agent => agent.agent_id === 'a')?.sequence).toBe(2));
    expect(managed.focusedId).toBeNull();
    expect(managed.connection).toBeNull();
    await managed.select('a');
    app!.rerender(<Harness source={source} rootId="other-root" />);
    await vi.waitFor(() => expect(managed.agents).toHaveLength(0));
    source.requests[1].response.resolve(view('a', 3));
    await new Promise(resolve => setTimeout(resolve, 20));
    expect(managed.agents).toHaveLength(0);
    expect(managed.focusedId).toBeNull();
  });

  it('confirms a late successful reply only for the still-current selection', async () => {
    const source = client();
    await mount(source);
    await seed(source, 'a');
    await managed.select('a');
    source.requests[0].response.reject(new Error('Agent control response timed out'));
    await vi.waitFor(() => expect(managed.connection?.status).toBe('unconfirmed'));
    source.requests[0].options?.onLateResponse?.(view('a', 2));
    await vi.waitFor(() => expect(managed.connection?.status).toBe('connected'));
    expect(managed.current?.sequence).toBe(2);
    await managed.perform('interrupt');
  });

  it('does not confirm from a late reply after retry or switching away and back', async () => {
    const source = client();
    await mount(source);
    await seed(source, 'a');
    await seed(source, 'b');
    await managed.select('a');
    source.requests[0].response.reject(new Error('timeout'));
    await vi.waitFor(() => expect(managed.connection?.status).toBe('unconfirmed'));
    await managed.select('b');
    await managed.select('a');
    source.requests[0].options?.onLateResponse?.(view('a', 2));
    await vi.waitFor(() => expect(managed.current?.sequence).toBe(2));
    expect(managed.connection?.status).toBe('connecting');
    await managed.retry();
    source.requests[2].options?.onLateResponse?.(view('a', 3));
    await vi.waitFor(() => expect(managed.current?.sequence).toBe(3));
    expect(managed.connection?.status).toBe('connecting');
    source.requests[3].response.resolve(view('a', 4));
    await vi.waitFor(() => expect(managed.connection?.status).toBe('connected'));
  });

  it('ignores late failures, wrong identities and replies after disconnect', async () => {
    const source = client();
    await mount(source);
    await seed(source, 'a');
    await managed.select('a');
    source.requests[0].response.reject(new Error('timeout'));
    await vi.waitFor(() => expect(managed.connection?.status).toBe('unconfirmed'));
    source.requests[0].options?.onLateResponse?.(view('a'), 'synthetic failure');
    expect(managed.connection?.status).toBe('unconfirmed');
    expect(() => source.requests[0].options?.onLateResponse?.(view('b'))).toThrow('identity mismatch');
    source.emit('disconnected');
    source.requests[0].options?.onLateResponse?.(view('a', 5));
    await new Promise(resolve => setTimeout(resolve, 20));
    expect(managed.current?.sequence).toBe(1);
    expect(managed.connection?.status).toBe('unconfirmed');
  });

  it('merges per-entry updates without losing other entries to reordered notifications', async () => {
    const source = client();
    await mount(source);
    await seed(source, 'a');
    const update = (id: string, sequence: number, text: string, isComplete = false) =>
      source.adapter.emit('context/agentEntry', {
        rootId: 'root', agentId: 'a', sequence, entry: { id, kind: 'thinking', text, isComplete },
      });
    update('r2', 4, 'second');
    update('r1', 3, 'first');
    await vi.waitFor(() => expect(managed.agents[0].entries).toHaveLength(3));
    update('r1', 2, 'stale');
    source.adapter.emit('context/agentSnapshot', {
      ...view('a', 2), status: 'completed',
    });
    await vi.waitFor(() => expect(managed.agents[0].status).toBe('completed'));
    expect(managed.agents[0].entries.find(entry => entry.id === 'r1')?.text).toBe('first');
    update('r1', 5, 'first complete', true);
    await vi.waitFor(() => expect(managed.agents[0].entries.find(entry => entry.id === 'r1')?.isComplete).toBe(true));
    source.adapter.emit('context/agentEntry', {
      rootId: 'other-root', agentId: 'a', sequence: 99,
      entry: { id: 'r1', kind: 'thinking', text: 'wrong root' },
    });
    await new Promise(resolve => setTimeout(resolve, 20));
    expect(managed.agents[0].sequence).toBe(5);
  });
});