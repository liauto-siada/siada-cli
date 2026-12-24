/**
 * One owner for terminal agent state, OSC 0 titles and OSC 7501 records.
 * Control sequences use the same captured stdout writer as Ink frames.
 * Automatic reporting requires a support reply through the UI input parser.
 */

import { flushTerminalOutput, writeToStdout } from './stdio.js';

export type ProgramStatusState =
  | 'idle'
  | 'working'
  | 'blocked'
  | 'done'
  | 'error'
  | 'clear';

/** Why a program is blocked: a permission prompt, a question, or auth. */
export type ProgramStatusKind = 'permission' | 'question' | 'auth';

export interface ProgramStatusReport {
  state: ProgramStatusState;
  kind?: ProgramStatusKind;
  /** Whole percentage, only meaningful for `working` / `blocked`. */
  progress?: number;
  /** Record id; reports without one replace the program's root record. */
  id?: string;
  /** Base64-encoded UTF-8, at most 192 bytes once decoded. */
  title?: string;
  /** Base64-encoded UTF-8, at most 2048 bytes once decoded. */
  msg?: string;
  /** Stable machine-readable program name. */
  app?: string;
}

export const PROGRAM_STATUS_APP = 'siada';

const OSC_PREFIX = '\x1b]7501;';
const ST = '\x07';

/** Hard limits from the spec; a report that breaks one is discarded whole. */
export const MAX_SEQUENCE_BYTES = 4096;
export const MAX_MESSAGE_BYTES = 2048;
export const MAX_TITLE_BYTES = 192;
export const MAX_APP_BYTES = 32;
export const MAX_ID_BYTES = 128;
export const MAX_ID_DEPTH = 8;
const MAX_ID_SEGMENT_BYTES = 32;

const VALID_STATES: readonly ProgramStatusState[] = [
  'idle',
  'working',
  'blocked',
  'done',
  'error',
  'clear',
];

const VALID_KINDS: readonly ProgramStatusKind[] = [
  'permission',
  'question',
  'auth',
];

const APP_PATTERN = /^[A-Za-z0-9_.+-]+$/;
const ID_SEGMENT_PATTERN = /^[A-Za-z0-9_.+-]+$/;

/**
 * Drop control characters (including newlines and tabs) and collapse the rest
 * to a single line. The spec forbids control characters in `msg` / `title`.
 */
export function sanitizeTerminalText(text: string): string {
  return text
    .replace(/[\u0000-\u001f\u007f-\u009f]/g, ' ')
    .replace(/[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]/g, '')
    .replace(/\s+/g, ' ')
    .trim();
}

/** Truncate on character boundaries so the UTF-8 encoding stays valid. */
function truncateUtf8(text: string, limitBytes: number): string {
  if (Buffer.byteLength(text, 'utf8') <= limitBytes) return text;
  let out = '';
  let used = 0;
  for (const char of text) {
    const size = Buffer.byteLength(char, 'utf8');
    if (used + size > limitBytes) break;
    out += char;
    used += size;
  }
  return out;
}

function encodeFreeText(text: string, limitBytes: number): string {
  const clean = truncateUtf8(sanitizeTerminalText(text), limitBytes);
  if (!clean) return '';
  return Buffer.from(clean, 'utf8').toString('base64');
}

/** Validate a hierarchical record id, returning undefined when malformed. */
function sanitizeId(id: string): string | undefined {
  const segments = id.split('/');
  if (segments.length === 0 || segments.length > MAX_ID_DEPTH) return undefined;
  for (const segment of segments) {
    if (!ID_SEGMENT_PATTERN.test(segment)) return undefined;
    if (Buffer.byteLength(segment, 'utf8') > MAX_ID_SEGMENT_BYTES) return undefined;
  }
  if (Buffer.byteLength(id, 'utf8') > MAX_ID_BYTES) return undefined;
  return id;
}

/**
 * Build one OSC 7501 sequence. Returns null when the report is invalid or
 * would exceed the sequence limit, so callers never emit a partial report.
 */
export function encodeProgramStatusReport(report: ProgramStatusReport): string | null {
  try {
    if (!VALID_STATES.includes(report.state)) return null;

    const pairs: string[] = [`state=${report.state}`];

    // `kind` is only defined for `blocked`; `progress` only for the two
    // in-flight states. Unknown combinations are dropped field by field, the
    // way a terminal would skip a malformed pair.
    if (report.state === 'blocked' && report.kind && VALID_KINDS.includes(report.kind)) {
      pairs.push(`kind=${report.kind}`);
    }
    if (
      (report.state === 'working' || report.state === 'blocked') &&
      typeof report.progress === 'number' &&
      Number.isFinite(report.progress)
    ) {
      const clamped = Math.max(0, Math.min(100, Math.floor(report.progress)));
      pairs.push(`progress=${clamped}`);
    }

    if (report.id) {
      const id = sanitizeId(report.id);
      // Dropping an invalid id would overwrite the root record instead.
      if (!id) return null;
      pairs.push(`id=${id}`);
    }

    const app = report.app === undefined ? PROGRAM_STATUS_APP : report.app;
    if (app) {
      const cleanApp = truncateUtf8(sanitizeTerminalText(app), MAX_APP_BYTES);
      if (APP_PATTERN.test(cleanApp)) pairs.push(`app=${cleanApp}`);
    }

    if (report.title) {
      const title = encodeFreeText(report.title, MAX_TITLE_BYTES);
      if (title) pairs.push(`title=${title}`);
    }
    if (report.msg) {
      const msg = encodeFreeText(report.msg, MAX_MESSAGE_BYTES);
      if (msg) pairs.push(`msg=${msg}`);
    }

    const sequence = `${OSC_PREFIX}${pairs.join(':')}${ST}`;
    if (Buffer.byteLength(sequence, 'utf8') > MAX_SEQUENCE_BYTES) return null;
    return sequence;
  } catch {
    return null;
  }
}

/**
 * Whether status reporting is enabled for this process.
 *
 * This checks eligibility, not confirmed support. The reporter probes eligible
 * terminals after the UI has attached its input parser, including on Windows.
 */
export function isProgramStatusEnabled(
  env: NodeJS.ProcessEnv = process.env,
  _platform: NodeJS.Platform = process.platform,
  stdoutIsTTY: boolean = Boolean(process.stdout?.isTTY),
): boolean {
  const raw = (env.SIADA_PROGRAM_STATUS ?? '').trim().toLowerCase();
  if (['0', 'false', 'off', 'no', 'disabled'].includes(raw)) return false;
  if (['1', 'true', 'on', 'yes', 'enabled'].includes(raw)) return true;
  return stdoutIsTTY;
}

interface SubAgentStatus {
  id: string;
  title: string;
  status: 'running' | 'completed' | 'failed' | 'cancelled';
}

const STATUS_LABELS: Record<ProgramStatusState, string> = {
  idle: 'Ready', working: 'Working', blocked: 'Waiting',
  done: 'Done', error: 'Error', clear: '',
};
const PROBE_TIMEOUT_MS = 1500;
export const PROGRAM_STATUS_QUERY = '\x1b]7501;?\x07\x1b[c';

export class TerminalStatusReporter {
  private root: ProgramStatusReport = { state: 'idle' };
  private title = 'cli';
  private records = new Map<string, ProgramStatusReport>();
  private sent = new Map<string, string>();
  private sentTitle = '';
  private support: 'unasked' | 'pending' | 'yes' | 'no' = 'unasked';
  private probeTimer: ReturnType<typeof setTimeout> | undefined;
  private active = false;
  private closed = false;
  private interrupted = false;
  private supportedStates: Set<string> | undefined;

  constructor(
    private readonly write: (sequence: string) => unknown = writeToStdout,
    private readonly env: NodeJS.ProcessEnv = process.env,
    private readonly isTTY: () => boolean = () => Boolean(process.stdout.isTTY),
  ) {}

  /** Called only after the UI input listener is registered. */
  startProbe(): void {
    if (this.closed || this.support !== 'unasked') return;
    this.active = true;
    if (!isProgramStatusEnabled(this.env, process.platform, this.isTTY())) {
      this.support = 'no';
    } else if (/^(1|true|on|yes|enabled)$/i.test(this.env.SIADA_PROGRAM_STATUS?.trim() ?? '')) {
      this.support = 'yes';
    } else if (this.env.TERM === 'dumb' || /^(st|rxvt)(-|$)/.test(this.env.TERM ?? '')) {
      this.support = 'no';
    } else {
      this.support = 'pending';
      this.probeTimer = setTimeout(() => this.settleProbe(false), PROBE_TIMEOUT_MS);
      this.probeTimer.unref?.();
      this.safeWrite(PROGRAM_STATUS_QUERY);
    }
    this.publish();
  }

  acceptResponse(body: string): void {
    const reply = body.replace(/\s+/g, '');
    if (this.support !== 'pending' || !/^7501;\?(?:$|[:;])/.test(reply)) return;
    const states = /(?:^|[:;])states=([a-z,]+)/.exec(reply.slice(6));
    if (states) this.supportedStates = new Set(states[1].split(','));
    this.settleProbe(true);
  }

  acceptDA1(): void {
    if (this.support === 'pending') this.settleProbe(false);
  }

  private settleProbe(supported: boolean): void {
    if (this.probeTimer) clearTimeout(this.probeTimer);
    this.probeTimer = undefined;
    this.support = supported ? 'yes' : 'no';
    this.publish();
  }

  setTitle(title: string): void {
    const clean = sanitizeTerminalText(title);
    if (!clean || this.closed) return;
    this.title = truncateUtf8(clean, 160);
    this.active = true;
    this.publish();
  }

  report(report: ProgramStatusReport): boolean {
    if (this.closed || !encodeProgramStatusReport(report)) return false;
    if (report.state === 'clear' && !report.id) {
      this.close();
      return true;
    }
    if (report.id) {
      if (report.state === 'clear') {
        for (const id of this.records.keys()) {
          if (id === report.id || id.startsWith(`${report.id}/`)) this.records.delete(id);
        }
      } else this.records.set(report.id, report);
    } else {
      this.root = { ...report };
    }
    this.active = true;
    return this.publish();
  }

  beginTurn(): void {
    this.interrupted = false;
    this.report({ state: 'working' });
  }

  finishTurn(): void {
    // input_ready is a boundary, not proof of success after an error/interrupt.
    if (this.root.state === 'error' || this.interrupted) return;
    if (this.root.state === 'working') {
      this.report({ state: 'done' });
    }
  }

  interruptTurn(): void {
    this.interrupted = true;
    this.records.clear();
    this.report({ state: 'idle' });
  }

  resumeInput(): void {
    // The response may arrive before the send promise settles.
    if (this.root.state === 'blocked' && !this.interrupted) this.report({ state: 'working' });
  }

  setSubAgents(items: SubAgentStatus[]): void {
    const next = new Map<string, ProgramStatusReport>();
    for (const item of items.slice(0, 32)) {
      const id = `agents/${item.id}`;
      const report: ProgramStatusReport = {
        id, title: item.title,
        state: item.status === 'running' ? 'working' :
          item.status === 'completed' ? 'done' : item.status === 'failed' ? 'error' : 'idle',
      };
      if (encodeProgramStatusReport(report)) next.set(id, report);
    }
    this.records = next;
    this.publish();
  }

  resetSession(): void {
    if (this.closed) return;
    if (this.sent.size && !this.safeWrite('\x1b]7501;state=clear\x07')) return;
    this.sent.clear();
    this.records.clear();
    this.interrupted = false;
    this.root = { state: 'idle' };
    this.title = 'cli';
    this.publish();
  }

  private safeWrite(sequence: string): boolean {
    try { this.write(sequence); return true; } catch { return false; }
  }

  private publish(): boolean {
    if (!this.active || this.closed) return false;
    const title = `siada-${this.title} | ${STATUS_LABELS[this.root.state]}`;
    const titleSequence = this.isTTY() && title !== this.sentTitle ? `\x1b]0;${title}\x07` : '';
    const next = new Map<string, string>();
    let sequences = titleSequence;
    if (this.support === 'yes') {
      for (const [id, report] of [['', this.root] as const, ...this.records.entries()]) {
        if (this.supportedStates && !this.supportedStates.has(report.state)) continue;
        const encoded = encodeProgramStatusReport(report);
        if (!encoded) continue;
        next.set(id, encoded);
        if (this.sent.get(id) !== encoded) sequences += encoded;
      }
      for (const id of this.sent.keys()) {
        if (id && !next.has(id)) sequences += `\x1b]7501;state=clear:id=${id}\x07`;
      }
    }
    if (!sequences || !this.safeWrite(sequences)) return false;
    if (titleSequence) this.sentTitle = title;
    if (this.support === 'yes') this.sent = next;
    return true;
  }

  close(): void {
    if (this.closed) return;
    if (this.probeTimer) clearTimeout(this.probeTimer);
    this.probeTimer = undefined;
    const sequences = (this.sent.size ? '\x1b]7501;state=clear\x07' : '') +
      (this.sentTitle ? '\x1b]0;\x07' : '');
    if (sequences) this.safeWrite(sequences);
    this.sent.clear();
    this.closed = true;
  }
}

let reporter = new TerminalStatusReporter();
process.on('exit', () => { reporter.close(); flushTerminalOutput(); });

export function reportProgramStatus(report: ProgramStatusReport): boolean { return reporter.report(report); }
export function startProgramStatusProbe(): void { reporter.startProbe(); }
export function handleProgramStatusResponse(body: string): void { reporter.acceptResponse(body); }
export function handleProgramStatusDA1(): void { reporter.acceptDA1(); }
export function setProgramStatusTitle(title: string): void { reporter.setTitle(title); }
export function beginProgramStatusTurn(): void { reporter.beginTurn(); }
export function finishProgramStatusTurn(): void { reporter.finishTurn(); }
export function interruptProgramStatusTurn(): void { reporter.interruptTurn(); }
export function resumeProgramStatusInput(): void { reporter.resumeInput(); }
export function setProgramStatusSubAgents(items: SubAgentStatus[]): void { reporter.setSubAgents(items); }
export function resetProgramStatusSession(): void { reporter.resetSession(); }
export function clearProgramStatus(): void { reporter.close(); flushTerminalOutput(); }
export function resetProgramStatusForTests(): void { reporter.close(); reporter = new TerminalStatusReporter(); }
