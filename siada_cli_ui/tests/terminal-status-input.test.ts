import { beforeEach, describe, expect, it, vi } from 'vitest';

const replies = vi.hoisted(() => ({ osc: vi.fn(), da1: vi.fn() }));
vi.mock('../src/utils/programStatus.js', () => ({
  handleProgramStatusResponse: replies.osc,
  handleProgramStatusDA1: replies.da1,
  startProgramStatusProbe: vi.fn(),
}));

import { emitKeys, type Key } from '../src/contexts/KeypressContext.js';

beforeEach(() => vi.clearAllMocks());

function parser() {
  const keys: Key[] = [];
  const input = emitKeys(key => keys.push(key));
  input.next();
  return {
    keys,
    feed(text: string) { for (const character of text) input.next(character); },
  };
}

describe('terminal status replies in the UI input parser', () => {
  it.each(['\x07', '\x1b\\'])('consumes fragmented OSC replies with terminator %j', terminator => {
    const input = parser();
    input.feed('\x1b]750');
    expect(replies.osc).not.toHaveBeenCalled();
    input.feed(`1;?:states=idle,working${terminator}`);
    input.feed('\x1b[?1;2c');
    input.feed('你');
    expect(replies.osc).toHaveBeenCalledWith('7501;?:states=idle,working');
    expect(replies.da1).toHaveBeenCalledOnce();
    expect(input.keys.map(key => key.sequence)).toEqual(['你']);
  });

  it('keeps OSC-looking pasted text out of capability detection', () => {
    const input = parser();
    input.feed('\x1b[200~\x1b]7501;?\x07\x1b[201~');
    expect(replies.osc).not.toHaveBeenCalled();
    expect(input.keys.map(key => key.sequence).join(''))
      .toBe('\x1b[200~\x1b]7501;?\x07\x1b[201~');
  });

  it('preserves the existing OSC 52 clipboard response', () => {
    const input = parser();
    input.feed(`\x1b]52;c;${Buffer.from('hello').toString('base64')}\x07`);
    expect(input.keys).toMatchObject([{ name: 'paste', sequence: 'hello' }]);
  });

  it('discards an oversized response through its terminator without leaking keys', () => {
    const input = parser();
    input.feed(`\x1b]7501;?${'a'.repeat(5000)}\x07z`);
    expect(replies.osc).not.toHaveBeenCalled();
    expect(input.keys.map(key => key.sequence)).toEqual(['z']);
  });
});