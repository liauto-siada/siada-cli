// Keep DEC modes separate: JediTerm may only apply the first CSI parameter.
// Pointer capture owns wheel input, so disable alternate-screen arrow synthesis.
export const ENABLE_MOUSE_TRACKING =
  '\x1b[?1007l\x1b[?1000h\x1b[?1002h\x1b[?1003h\x1b[?1006h';

// Release pointer capture without enabling synthetic arrow input during teardown.
export const DISABLE_MOUSE_TRACKING =
  '\x1b[?1003l\x1b[?1002l\x1b[?1000l\x1b[?1006l\x1b[?1007l';

export const SGR_MOUSE_REGEX = /^\x1b\[<(\d+);(\d+);(\d+)([mM])$/;
export const SGR_LEFT_DRAG = 32;
export const SGR_HOVER = 35;
export const SGR_MOUSE_MODIFIERS = 4 | 8 | 16;

export function sgrMouseMotionButton(sequence: string): number | undefined {
  const match = SGR_MOUSE_REGEX.exec(sequence);
  return match?.[4] === 'M' ? Number(match[1]) & ~SGR_MOUSE_MODIFIERS : undefined;
}
