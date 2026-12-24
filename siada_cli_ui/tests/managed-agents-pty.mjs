import { spawn } from 'node:child_process';
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { TerminalScreen } from './helpers/terminalScreen.ts';

const directory = mkdtempSync(join(tmpdir(), 'siada-managed-sdk-'));
const python = process.env.MANAGED_BACKEND_PYTHON;
if (!python) throw Error('Set MANAGED_BACKEND_PYTHON to the verified Python environment');
const bundle = process.env.MANAGED_UI_BUNDLE ?? fileURLToPath(new URL('../bundle/siada-ui.js', import.meta.url));
const backend = fileURLToPath(new URL('./fixtures/managed-agent-backend.py', import.meta.url));
const screen = new TerminalScreen(30, 100);
let raw = '';
let restarted = false;
const driver = spawn('python3', ['-u', '-c', String.raw`
import os,pty,fcntl,termios,struct,select,subprocess,signal,sys
m,s=pty.openpty()
fcntl.ioctl(s,termios.TIOCSWINSZ,struct.pack('HHHH',30,100,0,0))
args=['node',os.environ['MANAGED_UI_BUNDLE'],'--siada-path',os.environ['MANAGED_BACKEND_PYTHON'],
      '--siada-args',os.environ['MANAGED_FIXTURE_SCRIPT'], '--log-level','debug', os.environ['MANAGED_FIXTURE_DIR']]
def start():
 return subprocess.Popen(args,stdin=s,stdout=s,stderr=s,start_new_session=True)
def stop():
 if p.poll() is None:
  os.killpg(p.pid,signal.SIGTERM)
  try:p.wait(timeout=2)
  except subprocess.TimeoutExpired:
   os.killpg(p.pid,signal.SIGKILL);p.wait()
p=start()
pending=b''
try:
 while True:
  ready,_,_=select.select([m,sys.stdin.fileno()],[],[],0.05)
  if m in ready:
   try:data=os.read(m,65536)
   except OSError:break
   if data:sys.stdout.buffer.write(data);sys.stdout.buffer.flush()
  if sys.stdin.fileno() in ready:
   data=os.read(sys.stdin.fileno(),65536)
   if not data:break
   pending+=data
   while b'\n' in pending:
    line,pending=pending.split(b'\n',1)
    if line==b'quit':raise EOFError()
    if line==b'restart':
     stop();p=start();sys.stderr.write('PTY_RESTARTED\n');sys.stderr.flush();continue
    if line:os.write(m,bytes.fromhex(line.decode()))
except EOFError:pass
finally:
 stop();os.close(m);os.close(s)
`], { env: {
  ...process.env, TERM: 'xterm-256color', TERM_PROGRAM: 'WezTerm', FORCE_COLOR: '3',
  MANAGED_UI_BUNDLE: bundle, MANAGED_BACKEND_PYTHON: python,
  MANAGED_FIXTURE_SCRIPT: backend, MANAGED_FIXTURE_DIR: directory,
  SIADA_UI_CONFIG_DIR: join(directory, 'ui-config'), SIADA_UI_LOG_DIR: join(directory, 'ui-log'),
} });
driver.stdout.on('data', data => { raw += data.toString(); screen.feed(data.toString()); });
driver.stderr.on('data', data => {
  raw += data.toString();
  if (data.toString().includes('PTY_RESTARTED')) restarted = true;
});
const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
const send = text => driver.stdin.write(Buffer.from(text).toString('hex') + '\n');
const display = () => screen.display();
const wait = async (predicate, label, timeout = 12000) => {
  const deadline = Date.now() + timeout;
  while (!predicate()) {
    if (Date.now() > deadline) throw Error(`${label}\n${display()}\nRaw tail:\n${raw.slice(-2000)}`);
    await pause(30);
  }
};
const command = async text => {
  // A leading space avoids accepting a completion instead of submitting.
  const body = text.startsWith('/') ? ` ${text}` : text;
  send(`\x1b[200~${body}\x1b[201~`);
  await pause(450);
  send('\r');
  await pause(250);
};
const select = async title => {
  await click('Browse');
  await wait(() => display().includes('Browse hierarchy'), 'agent hierarchy browser');
  const lines = display().split('\n');
  const row = lines.findIndex(line => line.includes(title) && /[●✓■!×]/.test(line));
  assert(row >= 0, display());
  const column = lines[row].indexOf(title) + 1;
  const number = lines[row].match(/(\d+(?:\.\d+)*) Agent [AB]/)?.[1];
  const caption = number ? `${number} ${title}` : title;
  send(`\x1b[<0;${column};${row + 1}M`);
  await pause(60);
  send(`\x1b[<0;${column};${row + 1}m`);
  await wait(() => display().includes(`Switch to ${caption}`), `browse ${title}`);
  // Browsing never changes the input target; confirm the displayed identity.
  await click(`Switch to ${caption}`);
  await wait(() => display().includes(`Main agent⌄ › ${caption}`) && !display().includes('Browse hierarchy'), `select ${title}`);
};
const click = async (text, rowContains = text) => {
  const lines = display().split('\n');
  const row = lines.findLastIndex(line => line.includes(text) && line.includes(rowContains));
  assert(row >= 0, display());
  const column = lines[row].indexOf(text) + 1;
  send(`\x1b[<0;${column};${row + 1}M`);
  await pause(60);
  send(`\x1b[<0;${column};${row + 1}m`);
  await pause(250);
};

try {
  await wait(() => display().includes('Type a message') || display().includes('Type your message'), 'startup');
  assert(!display().includes('Main agent'), 'Root-only startup must hide agent navigation');
  await command('create agents');
  await wait(() => display().includes('Root delegated two agents'), 'real SDK children');
  await select('Agent A');
  if (process.env.MANAGED_DELAY_FIRST_RESUME) {
    assert(display().includes('Connecting'), 'Cached selection must open before the delayed reply');
    assert(display().includes('Type a message') || display().includes('Type your message'),
      'Connecting must preserve the composer');
    await wait(() => display().includes('Retry'), 'real 15-second control timeout', 18000);
    assert(display().includes('Agent A'), 'Timeout must retain the selected agent');
    assert(display().includes('showing received history'), 'Timeout must keep received history visible');
    await click('Retry', 'Browse');
    await wait(() => display().includes('running') && !display().includes('Unconfirmed') && !display().includes('Connecting'),
      'retry confirms live controls');
    await pause(1200);
    assert(!display().includes('Unconfirmed') && !display().includes('Connecting'),
      'Late timed-out reply must not invalidate the successful retry');
    console.log('PASS SNAPSHOT_FIRST_TIMEOUT_RETRY');
  }
  await command('/model gpt-4o');
  await wait(() => display().includes('gpt-5 → gpt-4o'), 'pending model');
  await command('finish work');
  await wait(() => display().includes('Agent A | gpt-5 | finished'), 'fixed model in current turn');
  await command('fresh followup');
  await wait(() => display().includes('Agent A | gpt-4o | finished'), 'new model and retained history');
  await select('Agent B');
  send('\x03');
  await wait(() => display().includes('cancelled'), 'targeted actual SDK cancellation');
  const index = readFileSync(join(directory, 'sessions', 'managed-sdk-root', 'managed_agents', '.runtime.lease'));
  assert(index !== undefined);
  driver.stdin.write('restart\n');
  await wait(() => restarted, 'PTY process restart');
  screen.feed('\x1bc');
  await wait(() => display().includes('Type a message') || display().includes('Type your message'), 'restart');
  await wait(() => display().includes('Agent A') && display().includes('Browse'), 'automatic restored roster');
  await select('Agent A');
  await wait(() => display().includes('Agent A | gpt-4o | finished'), 'restored agent transcript');
  await command('fresh followup after restart');
  await wait(() => display().includes('fresh followup after restart'), 'resumed input admitted');
  await wait(() => readFileSync(join(directory, 'audit.json'), 'utf8').includes('fresh followup after restart'),
    'resumed SDK model boundary');
  const audit = JSON.parse(readFileSync(join(directory, 'audit.json'), 'utf8'));
  assert(audit.some(item => item.model === 'gpt-4o' &&
    JSON.stringify(item.input).includes('finish work') &&
    JSON.stringify(item.input).includes('fresh followup after restart')),
    'Resumed model request must contain original context');
  console.log(`PASS MANAGED_AGENT_SDK_PTY ${directory}`);
  console.log(display());
} finally {
  driver.stdin.write('quit\n');
  await new Promise(resolve => driver.on('exit', resolve));
}