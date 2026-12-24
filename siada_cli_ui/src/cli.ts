#!/usr/bin/env node

/**
 * CLI entry point for siada-cli-ui.
 *
 * Responsibilities:
 *  - readVersion:     reads the package version from pyproject.toml
 *  - configureLogger: maps --debug / --log-level flags to internal LogLevel
 *  - parseSiadaArgs:  shell-like tokenizer for the --siada-args passthrough string
 *  - buildConfig:     resolves launch mode (executable vs. module) and builds ClientConfig
 *  - renderApp:       mounts the React/Ink component tree and manages the process lifecycle
 *  - createProgram:   declares all CLI flags and wires them to the action handler
 */

import { Command } from 'commander';
import { render } from '@jrichman/ink';
import React from 'react';
import { App } from './components/App.js';
import { configManager } from './utils/config.js';
import { logger, LogLevel, resolveLogLevel } from './utils/logger.js';
import { readFileSync } from 'fs';
import { join, dirname } from 'path';
import { fileURLToPath } from 'url';
import { printTerminalWarning, getTerminalInfoString } from './utils/terminalDetector.js';
import { KeypressProvider } from './contexts/KeypressContext.js';
import { createWorkingStdio } from './utils/stdio.js';
import { setTerminalTitle } from './utils/terminalTitle.js';
import { clearProgramStatus } from './utils/programStatus.js';
import { EditorTerminalContext } from './hooks/useEditorTerminal.js';
import { initializeWindowsRendering } from './utils/terminalWidth.js';
import { getTerminalInput, initializeWindowsInput } from './services/windowsConsole.js';
import { NoAltScreenContext } from './contexts/TerminalModeContext.js';
import { resolveTerminalMode } from './utils/terminalMode.js';
import { DISABLE_MOUSE_TRACKING } from './utils/terminalMouse.js';

const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);

// T0: module load complete (imports done, ready to run)
const _T0 = Date.now();

function readVersion(): string {
  try {
    const content = readFileSync(join(__dirname, '../../pyproject.toml'), 'utf-8');
    const match = content.match(/^version\s*=\s*"([^"]+)"/m);
    return match ? match[1] : '0.1.0';
  } catch (error) {
    logger.error('Failed to read version from pyproject.toml', error);
    return '0.1.0';
  }
}

function configureLogger(options: any): void {
  const level = resolveLogLevel(options);
  if (level === LogLevel.DEBUG) process.env.SIADA_DEBUG = '1';
  logger.setLevel(level);
}

function parseSiadaArgs(raw: string): string[] | undefined {
  if (!raw?.trim()) return undefined;
  const args: string[] = [];
  let current = '';
  let inQuote = false;
  let quoteChar = '';
  for (const char of raw.trim()) {
    if ((char === '"' || char === "'") && !inQuote) {
      inQuote = true;
      quoteChar = char;
    } else if (char === quoteChar && inQuote) {
      inQuote = false;
      quoteChar = '';
    } else if (char === ' ' && !inQuote) {
      if (current) { args.push(current); current = ''; }
    } else {
      current += char;
    }
  }
  if (current) args.push(current);
  logger.debug('Parsed siada-args', { count: args.length });
  return args;
}

function buildConfig(workingDir: string, options: any) {
  const pythonPath = options.pythonPath;
  const siadaModule = options.siadaModule;
  const useModuleMode = options.useModuleMode ?? (pythonPath && siadaModule ? true : undefined);

  return configManager.buildClientConfig({
    workingDir,
    model: options.model,
    temperature: options.temperature,
    maxTokens: options.maxTokens,
    thinking: options.thinking,
    reasoningEffort: options.reasoningEffort,
    parallelToolCalls: options.parallelToolCalls,
    siadaPath: options.siadaPath,
    pythonPath,
    siadaModule,
    useModuleMode,
    acpMode: options.acpMode,
    siadaArgs: parseSiadaArgs(options.siadaArgs),
  });
}

async function renderApp(config: any, options: any): Promise<void> {
  const { noAltScreen, alternateBuffer: useAlternateBuffer } = resolveTerminalMode(options);
  const consoleState = initializeWindowsRendering(
    config.pythonPath || process.env.SIADA_PYTHON_PATH,
    join(__dirname, '../../siada/entrypoint/windows_terminal_probe.py'),
  );
  await initializeWindowsInput(
    config.pythonPath || process.env.SIADA_PYTHON_PATH,
    join(__dirname, '../../siada/entrypoint/windows_console_input.py'),
    Boolean(consoleState),
    !noAltScreen,
  );
  const { stdout: inkStdout, stderr: inkStderr } = createWorkingStdio();
  let sessionIdOnExit: string | null = null;

  // Brand the terminal tab immediately at startup. The backend's session
  // title notification (which requires a successful model call) overwrites
  // this later.
  setTerminalTitle('cli');

  // The fixed three-pane layout uses a bounded full-screen frame. Ink can
  // update changed terminal rows without replaying the accumulated history.
  const app = React.createElement(
    EditorTerminalContext.Provider,
    { value: useAlternateBuffer },
    React.createElement(
      KeypressProvider,
      null,
      React.createElement(App, {
        config,
        initialPrompt: options.initialPrompt,
        onExit: (id) => { sessionIdOnExit = id; },
      })
    )
  );
  const AppWithProvider = React.createElement(
    NoAltScreenContext.Provider, { value: noAltScreen }, app,
  );
  // Clear inherited pointer reporting before input starts. Nested components
  // cannot reacquire it while --no-alt-screen is active.
  if (noAltScreen && inkStdout.isTTY) inkStdout.write(DISABLE_MOUSE_TRACKING);

  logger.info(`[ui-timing] phase=render_called        elapsed_ms=${Date.now() - _T0}`);
  const { waitUntilExit } = render(AppWithProvider, {
    stdout: inkStdout,
    stderr: inkStderr,
    stdin: getTerminalInput(),
    patchConsole: false,
    exitOnCtrlC: false,
    alternateBuffer: useAlternateBuffer,
    incrementalRendering: useAlternateBuffer,
    maxFps: useAlternateBuffer ? 60 : 30,
    onRender: ({ renderTime }: { renderTime: number }) => {
      if (renderTime > 100) logger.warn(`Slow render detected: ${renderTime}ms`);
    },
  });

  waitUntilExit().then(() => {
    clearProgramStatus();
    logger.info('Application exited normally');
    if (sessionIdOnExit) {
      process.stdout.write(`\nTo continue this session, run: siada-cli --resume ${sessionIdOnExit}\n`);
    }
    // Use setImmediate to give React one event-loop tick to flush any pending
    // state updates (e.g. setPluginManagerData(null)) before process.exit.
    // Without this, yoga WASM crashes during Ink's final render because the
    // PluginManager is still in the component tree when process.exit fires.
    setImmediate(() => process.exit(0));
  }).catch((error) => {
    clearProgramStatus();
    logger.error('Application exited with error', error);
    setImmediate(() => process.exit(1));
  });
}

function createProgram(): Command {
  return new Command()
    .name('siada-ui')
    .description('Terminal UI for siada-cli')
    .version(readVersion())
    .argument('[working-dir]', 'Working directory', process.cwd())
    .option('--initial-prompt <message>', 'Submit an initial message after the interactive UI is ready')
    .option('-m, --model <model>', 'AI model to use')
    .option('-t, --temperature <temperature>', 'Model temperature', parseFloat)
    .option('--max-tokens <tokens>', 'Maximum tokens', parseInt)
    .option('--thinking', 'Enable thinking/reasoning for models that support it')
    .option('--no-thinking', 'Disable thinking/reasoning')
    .option('--reasoning-effort <level>', 'Set reasoning effort level (low, medium, high)')
    .option('--parallel-tool-calls', 'Enable parallel tool calls for models that support it')
    .option('--no-parallel-tool-calls', 'Disable parallel tool calls')
    .option('--siada-path <path>', 'Path to siada-cli executable')
    .option('--python-path <path>', 'Path to Python interpreter (for module mode)')
    .option('--siada-module <path>', 'Path to siada-agenthub module directory')
    .option('--use-module-mode', 'Use Python module mode instead of executable')
    .option('--siada-args <args>', 'Additional arguments for siada-cli', '')
    .option('--acp-mode', 'Enable ACP mode for siada-agenthub communication (enabled by default)', true)
    .option('--no-acp-mode', 'Disable ACP mode')
    .option('--alternate-buffer', 'Use alternate screen buffer (full-screen mode)')
    .option('--no-alternate-buffer', 'Disable alternate buffer (redraw the bounded frame in the main screen)')
    .option('--no-alt-screen', 'Append output to terminal scrollback without alternate screen or mouse capture')
    .option('--debug', 'Enable debug logging')
    .option('--log-level <level>', 'Log level (debug, info, warn, error)', 'info');
}

function main(): void {
  process.on('uncaughtException', (error: Error) => {
    logger.error('Uncaught exception', error);
    process.exit(1);
  });

  process.on('unhandledRejection', (reason: any) => {
    logger.error('Unhandled rejection', reason);
    process.exit(1);
  });

  createProgram()
    .action((workingDir: string, options: any) => {
      configureLogger(options);
      logger.info(`[ui-timing] phase=logger_configured  elapsed_ms=${Date.now() - _T0}`);

      // Options include raw backend arguments and may contain credentials.
      logger.info('Starting siada-cli-ui', {
        workingDir,
        acpMode: options.acpMode !== false,
        alternateBuffer: resolveTerminalMode(options).alternateBuffer,
        noAltScreen: resolveTerminalMode(options).noAltScreen,
        useModuleMode: options.useModuleMode === true,
        debug: options.debug === true,
        logLevel: options.logLevel,
      });

      const config = buildConfig(workingDir, options);
      logger.info(`[ui-timing] phase=config_built        elapsed_ms=${Date.now() - _T0}`);
      logger.info(getTerminalInfoString());

      void renderApp(config, options).catch(error => {
        logger.error('Failed to render application', error);
        process.exit(1);
      });
    })
    .parse();
}

main();
