import { createHash } from 'node:crypto';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { describe, it, expect, vi } from 'vitest';
import { loadCurrentProjectSessions, stripTaskTags } from '../src/services/sessionLoader.js';

// Mirrors the Python-side wrap_user_input / strip_user_input tests
// (tests/services/memory/holographic/test_marker.py) — the backend wraps
// every raw user input in a <user_input>...</user_input> tag (see
// siada/services/memory/holographic/marker.py), and this helper is the
// frontend-side counterpart that recovers the human's literal text for
// display in the session list / history.
describe('stripTaskTags', () => {
  it('strips the legacy <task>...</task> wrapper and discards the tail', () => {
    expect(stripTaskTags('<task>Do the thing</task>\nSome trailing context')).toBe(
      'Do the thing'
    );
  });

  it('strips the <user_input> wrapper and discards the tail', () => {
    expect(stripTaskTags('<user_input>Hello there</user_input>\nSome trailing context')).toBe(
      'Hello there'
    );
  });

  it('uses the same start/end boundaries as <task>', () => {
    expect(
      stripTaskTags('prefix\n<user_input>Hello</user_input>\n<!--IM_CONTEXT_INJECTION:BEGIN-->meta<!--IM_CONTEXT_INJECTION:END-->')
    ).toBe('prefix\n<user_input>Hello');
  });

  it('stops at the first closing <user_input> tag', () => {
    expect(stripTaskTags('<user_input>a</user_input> and <user_input>b</user_input>')).toBe(
      'a'
    );
  });

  it('is a no-op when no tags are present', () => {
    expect(stripTaskTags('plain text, no tags')).toBe('plain text, no tags');
  });

  it('trims surrounding whitespace', () => {
    expect(stripTaskTags('  <user_input>padded</user_input>  ')).toBe('padded');
  });
});

it('projects JSONL messages for the session list when metadata is missing', () => {
  const home = mkdtempSync(join(tmpdir(), 'siada-session-list-'));
  vi.stubEnv(process.platform === 'win32' ? 'USERPROFILE' : 'HOME', home);
  try {
    const workspace = join(home, 'workspace');
    const hash = createHash('sha256').update(workspace).digest('hex');
    const folder = join(home, '.siada-cli', 'data', 'tmp', hash, 'sessions', 'sample');
    mkdirSync(folder, { recursive: true });
    const records = [
      { type: 'header', view: 'history', session_id: 'sample', jsonl_format_version: 1,
        record_count: 3, has_context_snapshot: false },
      { type: 'message', item_index: 1, payload: { role: 'assistant', content: 'reply' } },
      { type: 'ui.panel_toggled', payload: { panel: 'diff', open: true } },
      { type: 'message', item_index: 0,
        payload: { role: 'user', content: [{ type: 'input_text', text: 'migrated prompt' }] } },
    ];
    writeFileSync(join(folder, 'api_history.jsonl'), records.map(row => JSON.stringify(row)).join('\n') + '\n');
    writeFileSync(join(folder, 'api_history.json'), '{"items":[{"role":"user","content":"old backup"}]}');

    expect(loadCurrentProjectSessions(workspace)).toMatchObject([
      { firstUserMessage: 'migrated prompt', messageCount: 2 },
    ]);
  } finally {
    vi.unstubAllEnvs();
    rmSync(home, { recursive: true, force: true });
  }
});
