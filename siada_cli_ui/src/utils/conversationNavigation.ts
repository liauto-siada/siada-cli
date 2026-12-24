import type { Key } from '../hooks/useKeypress.js';

/** Keys owned by conversation reading rather than by the composer. */
export function isConversationNavigationKey(key: Key): boolean {
  if (key.cmd) return false;
  if (key.ctrl && key.alt && !key.shift && ['left', 'right'].includes(key.name)) return true;
  if (key.name === 'pageup' || key.name === 'pagedown') return true;
  if (key.ctrl && !key.alt && !key.shift &&
      ['up', 'down', 'home', 'end', 'g'].includes(key.name)) return true;
  return key.alt && !key.ctrl && !key.shift && ['up', 'down'].includes(key.name);
}