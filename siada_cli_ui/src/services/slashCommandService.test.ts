import { describe, it, expect } from 'vitest';
import { slashCommandService } from './slashCommandService.js';

describe('backend-approved command execution policy', () => {
  it('keeps the local agents command when backend commands replace the fallback list', async () => {
    slashCommandService.clear();
    expect((await slashCommandService.getCommand('agents'))?.kind).toBe('BUILTIN');
    slashCommandService.updateCommandsFromBackend([]);
    expect((await slashCommandService.getCommand('agents'))?.kind).toBe('BUILTIN');
    expect(slashCommandService.isImmediateCommand('/agents')).toBe(false);
  });

  it('only bypasses the prompt queue when the backend advertises immediate mode', () => {
    slashCommandService.updateCommandsFromBackend([
      { name: 'status', description: '', execution_mode: 'immediate' },
      { name: 'help', description: '', execution_mode: 'immediate' },
      { name: 'diff', description: '', execution_mode: 'immediate' },
      { name: 'clear', description: '' },
      { name: 'statusbar', description: '' },
    ]);
    expect(slashCommandService.isImmediateCommand(' /status ')).toBe(true);
    expect(slashCommandService.isImmediateCommand('/help')).toBe(true);
    expect(slashCommandService.isImmediateCommand('/diff')).toBe(true);
    expect(slashCommandService.isImmediateCommand('/diff unexpected')).toBe(true);
    for (const text of ['/stat', '/statusbar', '/clear', '!status', 'plain text']) {
      expect(slashCommandService.isImmediateCommand(text)).toBe(false);
    }
    slashCommandService.updateCommandsFromBackend([{ name: 'status', description: '' }]);
    expect(slashCommandService.isImmediateCommand('/status')).toBe(false);
    expect(slashCommandService.isImmediateCommand('/diff')).toBe(false);
  });
});