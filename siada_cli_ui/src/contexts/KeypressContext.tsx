/**
 * Keypress Context - Custom Input Processing
 * 
 * This module implements a custom keyboard input processing system
 * that bypasses macOS input method framework (HIToolbox/IMKInputSession).
 * 
 */

import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
} from 'react';
import { useApp, useStdin } from '@jrichman/ink';
import { logger } from '../utils/logger.js';
import { getTerminalInput } from '../services/windowsConsole.js';
import { createJediTermWheelFilter, isJediTerm, type DisposableKeypressHandler } from '../utils/jediTermWheel.js';
import { SGR_HOVER, SGR_MOUSE_MODIFIERS, SGR_MOUSE_REGEX } from '../utils/terminalMouse.js';
import { writeToStdout } from '../utils/stdio.js';
import { isOrcaTerminal } from '../utils/terminalDetector.js';
import { handleProgramStatusDA1, handleProgramStatusResponse, startProgramStatusProbe } from '../utils/programStatus.js';

// Timeouts for buffering sequences
export const ESC_TIMEOUT = 50;           // ESC key disambiguation timeout
export const PASTE_TIMEOUT = 5_000;      // Paste operation timeout (reduced from 30s to 5s)
export const BACKSLASH_ENTER_TIMEOUT = 5; // Backslash + Enter timeout
export const FAST_RETURN_TIMEOUT = 30;   // Fast return key timeout

// Special characters
const ESC = '\x1b'; // Escape character

// Focus reporting sequences
const FOCUS_IN = '\x1b[I';
const FOCUS_OUT = '\x1b[O';

// Mouse event detection
const X11_MOUSE_REGEX = /^\x1b\[M([\s\S]{3})/;

/**
 * Key information structure
 * 
 * Key interface for keyboard input events
 */
export interface Key {
  /** Key name (e.g., 'a', 'return', 'up', 'backspace') */
  name: string;
  /** Shift key pressed */
  shift: boolean;
  /** Alt/Option key pressed (Meta key on macOS) */
  alt: boolean;
  /** Ctrl key pressed */
  ctrl: boolean;
  /** Command/Windows/Super key pressed */
  cmd: boolean;
  /** Can this key be inserted as text */
  insertable: boolean;
  /** Raw sequence received */
  sequence: string;
}

export type KeypressHandler = (key: Key) => void;

/**
 * ANSI escape sequence to key info mapping.
 * `char` overrides `sequence` for insertable keys whose raw sequence is an
 * escape sequence rather than the printable character (e.g. numpad keys).
 */
const KEY_INFO_MAP: Record<
  string,
  { name: string; shift?: boolean; ctrl?: boolean; alt?: boolean; insertable?: boolean; char?: string }
> = {
  '[200~': { name: 'paste-start' },
  '[201~': { name: 'paste-end' },
  '[[A': { name: 'f1' },
  '[[B': { name: 'f2' },
  '[[C': { name: 'f3' },
  '[[D': { name: 'f4' },
  '[[E': { name: 'f5' },
  '[11~': { name: 'f1' },
  '[12~': { name: 'f2' },
  '[13~': { name: 'f3' },
  '[14~': { name: 'f4' },
  '[15~': { name: 'f5' },
  '[17~': { name: 'f6' },
  '[18~': { name: 'f7' },
  '[19~': { name: 'f8' },
  '[20~': { name: 'f9' },
  '[21~': { name: 'f10' },
  '[23~': { name: 'f11' },
  '[24~': { name: 'f12' },
  '[1~': { name: 'home' },
  '[2~': { name: 'insert' },
  '[3~': { name: 'delete' },
  '[4~': { name: 'end' },
  '[5~': { name: 'pageup' },
  '[6~': { name: 'pagedown' },
  '[7~': { name: 'home' },
  '[8~': { name: 'end' },
  '[A': { name: 'up' },
  '[B': { name: 'down' },
  '[C': { name: 'right' },
  '[D': { name: 'left' },
  '[E': { name: 'clear' },
  '[F': { name: 'end' },
  '[H': { name: 'home' },
  'OA': { name: 'up' },
  'OB': { name: 'down' },
  'OC': { name: 'right' },
  'OD': { name: 'left' },
  'OE': { name: 'clear' },
  'OF': { name: 'end' },
  'OH': { name: 'home' },
  'OP': { name: 'f1' },
  'OQ': { name: 'f2' },
  'OR': { name: 'f3' },
  'OS': { name: 'f4' },
  // Numeric keypad (application keypad mode, ESC O prefix)
  'OM': { name: 'return' },                               // Numpad Enter
  'Oj': { name: '*', insertable: true, char: '*' },       // Numpad *
  'Ok': { name: '+', insertable: true, char: '+' },       // Numpad +
  'Ol': { name: ',', insertable: true, char: ',' },       // Numpad ,
  'Om': { name: '-', insertable: true, char: '-' },       // Numpad -
  'On': { name: '.', insertable: true, char: '.' },       // Numpad .
  'Oo': { name: '/', insertable: true, char: '/' },       // Numpad /
  'Op': { name: '0', insertable: true, char: '0' },       // Numpad 0
  'Oq': { name: '1', insertable: true, char: '1' },       // Numpad 1
  'Or': { name: '2', insertable: true, char: '2' },       // Numpad 2
  'Os': { name: '3', insertable: true, char: '3' },       // Numpad 3
  'Ot': { name: '4', insertable: true, char: '4' },       // Numpad 4
  'Ou': { name: '5', insertable: true, char: '5' },       // Numpad 5
  'Ov': { name: '6', insertable: true, char: '6' },       // Numpad 6
  'Ow': { name: '7', insertable: true, char: '7' },       // Numpad 7
  'Ox': { name: '8', insertable: true, char: '8' },       // Numpad 8
  'Oy': { name: '9', insertable: true, char: '9' },       // Numpad 9
  '[9u': { name: 'tab' },
  '[13u': { name: 'return' },
  '[27u': { name: 'escape' },
  '[127u': { name: 'backspace' },
  // Numeric keypad (Kitty protocol CSI u codes)
  // Terminals that support the Kitty keyboard protocol (iTerm2, WezTerm,
  // Ghostty, ...) send these functional codes once CSI >1u is pushed, e.g.
  // ESC[57400u for Numpad 1. Codes per kitty key_encoding.py:
  // 57399-57408 = KP_0-9, 57409-57413 = decimal/divide/multiply/subtract/add,
  // 57414 = enter, 57415/57416 = equal/separator, 57417-57426 = navigation,
  // 57427 = begin.
  '[57399u': { name: '0', insertable: true, char: '0' },  // Numpad 0
  '[57400u': { name: '1', insertable: true, char: '1' },  // Numpad 1
  '[57401u': { name: '2', insertable: true, char: '2' },  // Numpad 2
  '[57402u': { name: '3', insertable: true, char: '3' },  // Numpad 3
  '[57403u': { name: '4', insertable: true, char: '4' },  // Numpad 4
  '[57404u': { name: '5', insertable: true, char: '5' },  // Numpad 5
  '[57405u': { name: '6', insertable: true, char: '6' },  // Numpad 6
  '[57406u': { name: '7', insertable: true, char: '7' },  // Numpad 7
  '[57407u': { name: '8', insertable: true, char: '8' },  // Numpad 8
  '[57408u': { name: '9', insertable: true, char: '9' },  // Numpad 9
  '[57409u': { name: '.', insertable: true, char: '.' },  // Numpad .
  '[57410u': { name: '/', insertable: true, char: '/' },  // Numpad /
  '[57411u': { name: '*', insertable: true, char: '*' },  // Numpad *
  '[57412u': { name: '-', insertable: true, char: '-' },  // Numpad -
  '[57413u': { name: '+', insertable: true, char: '+' },  // Numpad +
  '[57414u': { name: 'return' },                           // Numpad Enter
  '[57415u': { name: '=', insertable: true, char: '=' },  // Numpad =
  '[57416u': { name: ',', insertable: true, char: ',' },  // Numpad ,
  '[57417u': { name: 'left' },     // Numpad Left (NumLock off)
  '[57418u': { name: 'right' },    // Numpad Right
  '[57419u': { name: 'up' },       // Numpad Up
  '[57420u': { name: 'down' },     // Numpad Down
  '[57421u': { name: 'pageup' },   // Numpad Page Up
  '[57422u': { name: 'pagedown' }, // Numpad Page Down
  '[57423u': { name: 'home' },     // Numpad Home
  '[57424u': { name: 'end' },      // Numpad End
  '[57425u': { name: 'insert' },   // Numpad Insert
  '[57426u': { name: 'delete' },   // Numpad Delete
  '[57427u': { name: 'clear' },    // Numpad Begin (5 with NumLock off)
  // CSI u mode with modifiers (for Shift+Enter and Alt+Enter support)
  '[13;2u': { name: 'return', shift: true },  // Shift+Enter
  '[13;3u': { name: 'return', alt: true },    // Alt+Enter (Option+Enter on Mac)
  '[13;5u': { name: 'return', ctrl: true },   // Ctrl+Enter
  '[a': { name: 'up', shift: true },
  '[b': { name: 'down', shift: true },
  '[c': { name: 'right', shift: true },
  '[d': { name: 'left', shift: true },
  '[e': { name: 'clear', shift: true },
  '[2$': { name: 'insert', shift: true },
  '[3$': { name: 'delete', shift: true },
  '[5$': { name: 'pageup', shift: true },
  '[6$': { name: 'pagedown', shift: true },
  '[7$': { name: 'home', shift: true },
  '[8$': { name: 'end', shift: true },
  '[Z': { name: 'tab', shift: true },
  'Oa': { name: 'up', ctrl: true },
  'Ob': { name: 'down', ctrl: true },
  'Oc': { name: 'right', ctrl: true },
  'Od': { name: 'left', ctrl: true },
  'Oe': { name: 'clear', ctrl: true },
  '[2^': { name: 'insert', ctrl: true },
  '[3^': { name: 'delete', ctrl: true },
  '[5^': { name: 'pageup', ctrl: true },
  '[6^': { name: 'pagedown', ctrl: true },
  '[7^': { name: 'home', ctrl: true },
  '[8^': { name: 'end', ctrl: true },
};

/**
 * Mac Option key character mapping
 */
const MAC_ALT_KEY_CHARACTER_MAP: Record<string, string> = {
  '\u222B': 'b',
  '\u0192': 'f',
  '\u00B5': 'm',
};

const kUTF16SurrogateThreshold = 0x10000;
function charLengthAt(str: string, i: number): number {
  if (str.length <= i) return 1;
  const code = str.codePointAt(i);
  return code !== undefined && code >= kUTF16SurrogateThreshold ? 2 : 1;
}

// Terminals that natively support Kitty keyboard protocol (CSI >1u).
// Activating it makes Shift+Enter send ESC[13;2u instead of bare CR.
const KITTY_PROTOCOL_TERMINALS = new Set([
  'iTerm.app',
  'WezTerm',
  'ghostty',
  'WarpTerminal',
]);

/**
 * Check if the current terminal natively supports (and benefits from) the
 * Kitty keyboard protocol. Returns true for Kitty itself and other modern
 * terminals on the allowlist.
 */
function isKittyProtocolEnabled(): boolean {
  // Orca can send text and Enter together. CSI-u keeps Shift+Enter unambiguous.
  if (isOrcaTerminal()) return true;

  const term = process.env.TERM;
  const termProgram = process.env.TERM_PROGRAM;

  // Kitty terminal sets TERM to xterm-kitty or KITTY_WINDOW_ID
  if ((term && term.includes('kitty')) || process.env.KITTY_WINDOW_ID) {
    return true;
  }

  if (termProgram && KITTY_PROTOCOL_TERMINALS.has(termProgram)) {
    return true;
  }

  return false;
}

/**
 * Whether we should actively push the Kitty keyboard protocol stack entry
 * (CSI >1u) so the terminal sends extended modifier sequences.
 * Only for terminals that properly handle the push/pop stack — same list as
 * KITTY_PROTOCOL_TERMINALS plus Kitty itself.
 */
export function shouldEnableKittyKeyboard(): boolean {
  return isKittyProtocolEnabled();
}

/**
 * Parse mouse event from sequence
 * Returns true if the sequence is a mouse event (to be filtered out)
 */
function parseMouseEvent(sequence: string): boolean {
  // Check for SGR mouse mode: ESC[<Cb;Cx;CyM or ESC[<Cb;Cx;Cym
  if (SGR_MOUSE_REGEX.test(sequence)) {
    return true;
  }
  
  // Check for X11 mouse mode: ESC[Mcxy (3 bytes after M)
  if (X11_MOUSE_REGEX.test(sequence)) {
    return true;
  }
  
  return false;
}

/**
 * Filter out non-keyboard events (mouse and focus events).
 * SGR motion, wheel events and button presses become named,
 * non-insertable events for views that enable mouse reporting.
 */
function nonKeyboardEventFilter(
  keypressHandler: KeypressHandler,
): KeypressHandler {
  let leftPressed = false;
  return (key: Key) => {
    const mouseMatch = SGR_MOUSE_REGEX.exec(key.sequence);
    if (mouseMatch) {
      const button = parseInt(mouseMatch[1], 10);
      // Reworked JediTerm omits the motion bit on no-button mouse movement.
      // Restrict normalization to its identity; button 3 is ambiguous elsewhere.
      const jediTermHover = (button & ~SGR_MOUSE_MODIFIERS) === 3 && mouseMatch[4] === 'M' &&
        isJediTerm();
      const normalizedButton = jediTermHover ? button | 32 : button;
      const baseButton = normalizedButton & ~SGR_MOUSE_MODIFIERS;
      const mouseKey = {
        ...key, shift: Boolean(button & 4), alt: Boolean(button & 8),
        ctrl: Boolean(button & 16), insertable: false,
        sequence: jediTermHover
          ? `\x1b[<${normalizedButton};${mouseMatch[2]};${mouseMatch[3]}M`
          : key.sequence,
      };
      if ((baseButton & 32) && !(baseButton & 64) && mouseMatch[4] === 'M') {
        // A mouse-up can be lost when the pointer leaves the terminal. A
        // no-button report ends the press without synthesizing a click.
        if (baseButton === SGR_HOVER) leftPressed = false;
        keypressHandler({ ...mouseKey, name: 'mousemove' });
      } else if (baseButton === 64) {
        keypressHandler({ ...mouseKey, name: 'wheelup' });
      } else if (baseButton === 65) {
        keypressHandler({ ...mouseKey, name: 'wheeldown' });
      } else if (baseButton === 0 && mouseMatch[4] === 'M') {
        leftPressed = true;
        keypressHandler({ ...mouseKey, name: 'mouseclick' });
      } else if (baseButton === 1 && mouseMatch[4] === 'M') {
        keypressHandler({ ...mouseKey, name: 'mousemiddle' });
      } else if (baseButton === 2 && mouseMatch[4] === 'M') {
        keypressHandler({ ...mouseKey, name: 'mouseright' });
      } else if (baseButton === 0 && mouseMatch[4] === 'm' && leftPressed) {
        leftPressed = false;
        keypressHandler({ ...mouseKey, name: 'mouserelease' });
      }
      // Middle/right releases never activate a control or paste a second time.
      return;
    }
    if (
      !parseMouseEvent(key.sequence) &&
      key.sequence !== FOCUS_IN &&
      key.sequence !== FOCUS_OUT
    ) {
      keypressHandler(key);
    }
  };
}

/**
 * Converts return keys pressed quickly after other keys into plain
 * insertable return characters.
 *
 * This is to accommodate older terminals that paste text without bracketing.
 */
function bufferFastReturn(keypressHandler: KeypressHandler): KeypressHandler {
  let lastKeyTime = 0;
  return (key: Key) => {
    // Pointer reports must not turn the next Enter into a pasted newline.
    if (parseMouseEvent(key.sequence) || key.sequence === FOCUS_IN || key.sequence === FOCUS_OUT) {
      keypressHandler(key);
      return;
    }
    const now = Date.now();
    if (key.name === 'return' && now - lastKeyTime <= FAST_RETURN_TIMEOUT) {
      keypressHandler({
        ...key,
        name: 'return',
        shift: true, // to make it a newline, not a submission
        alt: false,
        ctrl: false,
        cmd: false,
        sequence: '\r',
        insertable: true,
      });
    } else {
      keypressHandler(key);
    }
    lastKeyTime = now;
  };
}

/**
 * Core ANSI parser generator
 *
 * Exported for unit tests (tests/numpad-keypress.test.ts).
 */
export function* emitKeys(
  keypressHandler: KeypressHandler,
): Generator<void, void, string> {
  let bracketedPaste = false;
  while (true) {
    let ch = yield;
    let sequence = ch;
    let escaped = false;
    let name: string | undefined = undefined;
    let ctrl = false;
    let alt = false;
    let cmd = false;
    let shift = false;
    let code: string | undefined = undefined;
    let insertable = false;

    if (ch === ESC) {
      escaped = true;
      ch = yield;
      sequence += ch;
      if (ch === ESC) {
        ch = yield;
        sequence += ch;
      }
    }

    if (escaped && (ch === 'O' || ch === '[' || ch === ']')) {
      // ANSI escape sequence
      code = ch;
      let modifier = 0;

      if (ch === ']') {
        // OSC sequence
        // ESC ] <params> ; <data> BEL
        // ESC ] <params> ; <data> ESC \
        let buffer = '';
        let terminator = '';
        let overflow = false;

        // Read until BEL, `ESC \`, or timeout (empty string)
        while (true) {
          const next = yield;
          if (next === '' || next === '\u0007') {
            terminator = next;
            break;
          } else if (next === ESC) {
            const afterEsc = yield;
            if (afterEsc === '' || afterEsc === '\\') {
              terminator = next + afterEsc;
              break;
            }
            if (!overflow) buffer += next + afterEsc;
            if (buffer.length > 4096) { buffer = ''; overflow = true; }
            continue;
          }
          if (!overflow) buffer += next;
          // Query replies are bounded; a malformed terminal must not grow
          // the input parser indefinitely.
          if (buffer.length > 4096) { buffer = ''; overflow = true; }
        }

        if (overflow) continue;
        if (bracketedPaste) {
          keypressHandler({
            name: 'text', shift: false, alt: false, ctrl: false, cmd: false,
            insertable: true, sequence: `${sequence}${buffer}${terminator}`,
          });
          continue;
        }
        handleProgramStatusResponse(buffer);

        // Check for OSC 52 (Clipboard) response
        // Format: 52;c;<base64> or 52;p;<base64>
        const match = /^52;[cp];(.*)$/.exec(buffer);
        if (match) {
          try {
            const base64Data = match[1];
            const decoded = Buffer.from(base64Data, 'base64').toString('utf-8');
            keypressHandler({
              name: 'paste',
              shift: false,
              alt: false,
              ctrl: false,
              cmd: false,
              insertable: true,
              sequence: decoded.replace(/\r\n/g, '\n').replace(/\r/g, '\n'),
            });
          } catch (_e) {
            logger.warn('Failed to decode OSC 52 clipboard data', {
              component: 'KeypressContext',
              operation: 'osc52_decode_error',
            });
          }
        }

        continue; // resume main loop
      } else if (ch === 'O') {
        ch = yield;
        sequence += ch;
        if (ch >= '0' && ch <= '9') {
          modifier = parseInt(ch, 10) - 1;
          ch = yield;
          sequence += ch;
        }
        code += ch;
      } else if (ch === '[') {
        ch = yield;
        sequence += ch;
        if (ch === '[') {
          code += ch;
          ch = yield;
          sequence += ch;
        }

        const cmdStart = sequence.length - 1;
        if (ch === '?' || ch === '>') {
          ch = yield;
          sequence += ch;
        }
        while (ch >= '0' && ch <= '9') {
          ch = yield;
          sequence += ch;
        }

        if (ch === ';') {
          while (ch === ';') {
            ch = yield;
            sequence += ch;
            while (ch >= '0' && ch <= '9') {
              ch = yield;
              sequence += ch;
            }
          }
        } else if (ch === '<') {
          // SGR mouse mode
          ch = yield;
          sequence += ch;
          // Don't skip on empty string here to avoid timeouts on slow events.
          while (ch === '' || ch === ';' || (ch >= '0' && ch <= '9')) {
            ch = yield;
            sequence += ch;
          }
        } else if (ch === 'M') {
          // X11 mouse mode
          // three characters after 'M'
          ch = yield;
          sequence += ch;
          ch = yield;
          sequence += ch;
          ch = yield;
          sequence += ch;
        }

        const cmd = sequence.slice(cmdStart);
        let match;

        if (!bracketedPaste && /^\?[0-9;]*c$/.test(cmd)) {
          handleProgramStatusDA1();
          continue;
        }
        if ((match = /^(\d+)(?:;(\d+))?(?:;(\d+))?([~^$u])$/.exec(cmd))) {
          if (match[1] === '27' && match[3] && match[4] === '~') {
            code += match[3] + 'u';
            modifier = parseInt(match[2] ?? '1', 10) - 1;
          } else {
            code += match[1] + match[4];
            modifier = parseInt(match[2] ?? '1', 10) - 1;
          }
        } else if ((match = /^(\d+)?(?:;(\d+))?([A-Za-z])$/.exec(cmd))) {
          code += match[3];
          modifier = parseInt(match[2] ?? match[1] ?? '1', 10) - 1;
        } else {
          code += cmd;
        }
      }

      ctrl = !!(modifier & 4);
      alt = !!(modifier & 2);
      cmd = !!(modifier & 8);
      shift = !!(modifier & 1);

      const keyInfo = KEY_INFO_MAP[code];
      if (code === '[200~') bracketedPaste = true;
      if (code === '[201~') bracketedPaste = false;
      if (keyInfo) {
        name = keyInfo.name;
        if (keyInfo.shift) shift = true;
        if (keyInfo.ctrl) ctrl = true;
        if (keyInfo.alt) alt = true;
        if (keyInfo.insertable) insertable = true;
        // For keys whose raw ESC sequence is not the printable char (e.g. numpad),
        // override sequence so that buffer.insert() receives the correct character.
        if (keyInfo.char) sequence = keyInfo.char;
      } else {
        name = 'undefined';
        if ((ctrl || alt) && (code.endsWith('u') || code.endsWith('~'))) {
          const codeNumber = parseInt(code.slice(1, -1), 10);
          if (
            codeNumber >= 'a'.charCodeAt(0) &&
            codeNumber <= 'z'.charCodeAt(0)
          ) {
            name = String.fromCharCode(codeNumber);
          }
        }
      }
    } else if (ch === '\r') {
      name = 'return';
      alt = escaped;
    } else if (ch === '\n') {
      // Ctrl+J sends \x0a (line feed), which should be treated as ctrl+j for newline insertion
      // Regular Enter key sends \r or \r\n, not just \n
      // So if we receive just \n without escape, it's likely Ctrl+J
      if (!escaped) {
        name = 'j';
        ctrl = true;
        logger.debug('🔥 Ctrl+J detected (line feed)', {
          component: 'KeypressContext',
          operation: 'parse_ctrl_j',
          charCode: ch.charCodeAt(0),
          hexCode: '\\x0a',
          parsedName: 'j',
          ctrl: true,
        });
      } else {
        name = 'enter';
        alt = escaped;
      }
    } else if (ch === '\t') {
      name = 'tab';
      alt = escaped;
    } else if (ch === '\b' || ch === '\x7f') {
      name = 'backspace';
      alt = escaped;
    } else if (ch === ESC) {
      name = 'escape';
      alt = escaped;
    } else if (ch === ' ') {
      name = 'space';
      alt = escaped;
      insertable = true;
    } else if (!escaped && ch <= '\x1a') {
      name = String.fromCharCode(ch.charCodeAt(0) + 'a'.charCodeAt(0) - 1);
      ctrl = true;
      
      logger.debug('🔥 Control character parsed', {
        component: 'KeypressContext',
        operation: 'parse_control_char',
        charCode: ch.charCodeAt(0),
        hexCode: '\\x' + ch.charCodeAt(0).toString(16).padStart(2, '0'),
        parsedName: name,
        ctrl: true,
      });
    } else if (/^[0-9A-Za-z]$/.exec(ch) !== null) {
      name = ch.toLowerCase();
      shift = /^[A-Z]$/.exec(ch) !== null;
      alt = escaped;
      insertable = true;
    } else if (MAC_ALT_KEY_CHARACTER_MAP[ch] && process.platform === 'darwin') {
      name = MAC_ALT_KEY_CHARACTER_MAP[ch];
      alt = true;
    } else if (sequence === `${ESC}${ESC}`) {
      name = 'escape';
      alt = true;
      keypressHandler({
        name: 'escape',
        ctrl,
        alt,
        cmd,
        shift,
        insertable: false,
        sequence: ESC,
      });
    } else if (escaped) {
      name = ch.length ? undefined : 'escape';
      alt = true;
    } else {
      insertable = true;
    }

    if (
      (sequence.length !== 0 && (name !== undefined || escaped)) ||
      charLengthAt(sequence, 0) === sequence.length
    ) {
      keypressHandler({
        name: name || '',
        ctrl,
        alt,
        cmd,
        shift,
        insertable,
        sequence,
      });
    }
  }
}

function createDataListener(keypressHandler: KeypressHandler) {
  const parser = emitKeys(keypressHandler);
  parser.next();

  let timeoutId: NodeJS.Timeout;
  return (data: string) => {
    clearTimeout(timeoutId);
    for (const char of data) {
      parser.next(char);
    }
    if (data.length !== 0) {
      timeoutId = setTimeout(() => parser.next(''), ESC_TIMEOUT);
    }
  };
}

/**
 * Buffers paste events between paste-start and paste-end sequences.
 * Will flush the buffer if no data is received for PASTE_TIMEOUT ms or
 * when a null key is received.
 */
function bufferPaste(keypressHandler: KeypressHandler): KeypressHandler {
  const bufferer = (function* (): Generator<void, void, Key | null> {
    while (true) {
      let key = yield;

      if (key === null) {
        continue;
      } else if (key.name !== 'paste-start') {
        keypressHandler(key);
        continue;
      }

      let buffer = '';
      while (true) {
        const timeoutId = setTimeout(() => bufferer.next(null), PASTE_TIMEOUT);
        key = yield;
        clearTimeout(timeoutId);

        if (key === null) {
          // Paste timeout occurred
          logger.warn('Paste operation timed out', {
            component: 'KeypressContext',
            operation: 'paste_timeout',
            timeout: PASTE_TIMEOUT,
            bufferLength: buffer.length,
          });
          break;
        }

        if (key.name === 'paste-end') {
          break;
        }
        buffer += key.sequence;
      }

      // Remove trailing newlines to prevent accidental submission.
      // Terminals deliver pasted newlines as '\r' in bracketed paste mode;
      // normalize to '\n' so multi-line pastes keep their line structure.
      const cleanedBuffer = buffer
        .replace(/[\r\n]+$/, '')
        .replace(/\r\n/g, '\n')
        .replace(/\r/g, '\n');

      logger.debug('[KeypressContext] bufferPaste done', {
        rawBufferLength: buffer.length,
        cleanedBufferLength: cleanedBuffer.length,
        isEmpty: cleanedBuffer.length === 0,
      });

      // Emit the paste event even when empty so the input component can
      // check the OS clipboard for an image (macOS Cmd+V with image data).
      keypressHandler({
        name: 'paste',
        shift: false,
        alt: false,
        ctrl: false,
        cmd: false,
        insertable: cleanedBuffer.length > 0,
        sequence: cleanedBuffer,
      });
    }
  })();
  bufferer.next(); // prime the generator so it starts listening.

  return (key: Key) => bufferer.next(key);
}

/**
 * Buffers "/" keys to see if they are followed return.
 * Will flush the buffer if no data is received for BACKSLASH_ENTER_TIMEOUT ms
 * or when a null key is received.
 */
function bufferBackslashEnter(
  keypressHandler: KeypressHandler,
): KeypressHandler {
  const bufferer = (function* (): Generator<void, void, Key | null> {
    while (true) {
      const key = yield;

      if (key == null) {
        continue;
      } else if (key.sequence !== '\\') {
        keypressHandler(key);
        continue;
      }

      const timeoutId = setTimeout(
        () => bufferer.next(null),
        BACKSLASH_ENTER_TIMEOUT,
      );
      const nextKey = yield;
      clearTimeout(timeoutId);

      if (nextKey === null) {
        keypressHandler(key);
      } else if (nextKey.name === 'return') {
        keypressHandler({
          ...nextKey,
          shift: true,
          sequence: '\r', // Corrected escaping for newline
        });
      } else {
        keypressHandler(key);
        keypressHandler(nextKey);
      }
    }
  })();
  bufferer.next(); // prime the generator so it starts listening.

  return (key: Key) => bufferer.next(key);
}

interface KeypressContextValue {
  subscribe: (handler: KeypressHandler) => void;
  unsubscribe: (handler: KeypressHandler) => void;
}

/** Build the input chain independently of stdin so protocol behavior is testable. */
export function createKeypressProcessor(keypressHandler: KeypressHandler): DisposableKeypressHandler {
  const wheelFilter = createJediTermWheelFilter(keypressHandler);
  let processor = nonKeyboardEventFilter(wheelFilter);
  if (!isKittyProtocolEnabled()) processor = bufferFastReturn(processor);
  return Object.assign(bufferPaste(bufferBackslashEnter(processor)), { dispose: wheelFilter.dispose });
}

const KeypressContext = createContext<KeypressContextValue | undefined>(
  undefined,
);

export function useKeypressContext() {
  const context = useContext(KeypressContext);
  if (!context) {
    throw new Error(
      'useKeypressContext must be used within a KeypressProvider',
    );
  }
  return context;
}

/**
 * useKeypress - Subscribe to keypress events (enhanced version)
 * 
 * A React Hook-idiomatic interface that handles subscribe/unsubscribe automatically.
 * 
 * @example
 * ```typescript
 * useKeypress((key) => {
 *   if (key.insertable && key.sequence) {
 *     buffer.insert(key.sequence);
 *   }
 * }, { isActive: focus && !disabled });
 * ```
 * 
 * @param handler - Keypress event handler function
 * @param options - Configuration options
 * @param options.isActive - Whether the subscription is active (default: true)
 */
export function useKeypress(
  handler: KeypressHandler,
  options: { isActive?: boolean } = {}
): void {
  const context = useContext(KeypressContext);
  const { isActive = true } = options;
  
  // Use ref to hold the latest handler, avoiding repeated subscribe/unsubscribe
  const handlerRef = useRef(handler);
  
  // Update handler ref without re-subscribing
  useEffect(() => {
    handlerRef.current = handler;
  }, [handler]);
  
  useEffect(() => {
    if (!context) {
      console.warn('[useKeypress] KeypressProvider not found in component tree');
      return;
    }
    
    if (!isActive) {
      return;
    }
    
    // Wrapper always calls the latest handler ref
    const wrappedHandler = (key: Key) => {
      handlerRef.current(key);
    };
    
    // Subscribe to keypress events
    context.subscribe(wrappedHandler);
    
    // Unsubscribe on unmount or when isActive becomes false
    return () => {
      context.unsubscribe(wrappedHandler);
    };
  }, [context, isActive]);
}

export function KeypressProvider({
  children,
}: {
  children: React.ReactNode;
}) {
  const { stdin, setRawMode } = useStdin();
  const { selection } = useApp();

  const subscribers = useRef<Set<KeypressHandler>>(new Set()).current;
  
  const subscribe = useCallback(
    (handler: KeypressHandler) => subscribers.add(handler),
    [subscribers],
  );
  
  const unsubscribe = useCallback(
    (handler: KeypressHandler) => subscribers.delete(handler),
    [subscribers],
  );
  
  const broadcast = useCallback(
    (key: Key) => {
      // Resolve once before broadcasting: copying can synchronously clear the
      // selection, but later subscribers must not reinterpret this click as paste.
      const rightCopy = key.name === 'mouseright' && !key.ctrl && !key.cmd &&
        !key.alt && !key.shift;
      if ((((key.ctrl || key.cmd) && key.name === 'c') || rightCopy) &&
        selection && !selection.isCollapsed) {
        key = { ...key, name: 'selectioncopy', insertable: false };
      } else if (key.name === 'escape' && selection && !selection.isCollapsed) {
        key = { ...key, name: 'selectionclear', insertable: false };
      }
      if (key.name !== 'mousemove') {
        logger.debug('🔥 Broadcasting key event', {
          component: 'KeypressContext',
          operation: 'broadcast',
          keyName: !key.insertable && Array.from(key.name).length > 1 ? key.name : undefined,
          insertable: key.insertable,
          ctrl: key.ctrl,
          alt: key.alt,
          cmd: key.cmd,
          shift: key.shift,
          sequenceLength: key.sequence.length,
          subscriberCount: subscribers.size,
        });
      }
      
      subscribers.forEach((handler) => handler(key));
    },
    [subscribers, selection],
  );

  useEffect(() => {
    const wasRaw = stdin.isRaw;
    const terminalInput = getTerminalInput();
    
    if (wasRaw === false) {
      setRawMode(true);
    }

    const processor = createKeypressProcessor(broadcast);
    const dataListener = createDataListener(processor);

    // Preserve the direct-stdin path on ordinary terminals. Native Windows
    // uses the shared bridge stream so libuv cannot consume Win32 records.
    
    logger.info('Using terminal input stream', {
      component: 'KeypressContext',
      operation: 'use_terminal_input',
      source: terminalInput === process.stdin ? 'stdin' : 'native-console',
      inkStdinFlowing: stdin.readableFlowing,
      processStdinFlowing: terminalInput.readableFlowing,
    });
    
    // Piped/development input can lack a raw-mode interface.
    const canSetProcessRawMode = typeof terminalInput.setRawMode === 'function';
    if (!terminalInput.isRaw && canSetProcessRawMode) {
      terminalInput.setRawMode(true);
      logger.info('🔥 Set process.stdin to raw mode', {
        component: 'KeypressContext',
        operation: 'set_raw_mode',
      });
    } else if (!canSetProcessRawMode) {
      logger.warn('process.stdin.setRawMode is unavailable; using existing stdin mode', {
        component: 'KeypressContext',
        operation: 'set_raw_mode_unavailable',
        inkStdinIsRaw: stdin.isRaw,
        processStdinIsTTY: terminalInput.isTTY,
      });
    }
    
    // Set encoding and ensure flowing mode
    terminalInput.setEncoding('utf8');
    terminalInput.resume();
    
    // Enable Bracketed Paste Mode
    // When enabled, the terminal wraps pasted text with ESC[200~ ... ESC[201~
    // This allows bufferPaste() to detect and batch the entire paste as one event
    // instead of processing each character individually (which causes freeze on large pastes)
    if (process.stdout.isTTY) {
      writeToStdout('\x1b[?2004h'); // Enable bracketed paste mode
      logger.info('Bracketed paste mode enabled', {
        component: 'KeypressContext',
        operation: 'enable_bracketed_paste',
      });
    }

    // Enable Kitty keyboard protocol on supported terminals (iTerm2, WezTerm,
    // Ghostty, Warp, Kitty). This pushes a mode stack entry (CSI >1u) that
    // makes the terminal send ESC[13;2u for Shift+Enter (instead of bare CR),
    // enabling reliable newline-vs-submit disambiguation.
    const kittyEnabled = shouldEnableKittyKeyboard() && process.stdout.isTTY;
    if (kittyEnabled) {
      writeToStdout('\x1b[>1u'); // Push Kitty keyboard protocol (flags=1)
      logger.info('Kitty keyboard protocol enabled', {
        component: 'KeypressContext',
        operation: 'enable_kitty_keyboard',
        termProgram: process.env.TERM_PROGRAM,
      });
    }
    
    logger.info('🔥 Process.stdin configured', {
      component: 'KeypressContext',
      operation: 'configure_process_stdin',
      encoding: 'utf8',
      flowingAfter: terminalInput.readableFlowing,
      isRaw: terminalInput.isRaw,
    });
    
    // Register data event listener
    const handleData = (chunk: Buffer | string) => {
      const data = typeof chunk === 'string' ? chunk : chunk.toString('utf8');
      
      // All-motion tracking can produce hundreds of reports per second.
      if (!/^(?:\x1b\[<\d+;\d+;\d+[mM])+$/.test(data)) {
        logger.debug('🔥 Process.stdin data received', {
          component: 'KeypressContext',
          operation: 'process_stdin_data',
          chunkLength: data.length,
          containsCtrlC: data.includes('\x03'),
        });
      }
      
      dataListener(data);
    };
    terminalInput.on('data', handleData);
    startProgramStatusProbe();
    
    logger.info('✅ Process.stdin listener registered', {
      component: 'KeypressContext',
      operation: 'listener_registration',
      listenerCount: terminalInput.listenerCount('data'),
    });

    return () => {
      processor.dispose();
      // Disable Bracketed Paste Mode on cleanup
      if (process.stdout.isTTY) {
        writeToStdout('\x1b[?2004l'); // Disable bracketed paste mode
      }
      // Pop Kitty keyboard protocol stack entry if we pushed one
      if (kittyEnabled) {
        writeToStdout('\x1b[<u'); // Pop Kitty keyboard protocol
      }
      terminalInput.removeListener('data', handleData);
      if (wasRaw === false) {
        setRawMode(false);
      }
    };
  }, [stdin, setRawMode, broadcast]);

  return (
    <KeypressContext.Provider value={{ subscribe, unsubscribe }}>
      {children}
    </KeypressContext.Provider>
  );
}
