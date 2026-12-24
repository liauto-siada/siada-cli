import { setProgramStatusTitle } from './programStatus.js';

/** Keep session identity and agent state in one terminal title owner. */
export function setTerminalTitle(title: string): void {
  setProgramStatusTitle(title);
}
