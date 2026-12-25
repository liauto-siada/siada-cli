import { createServer } from 'node:http';
import { readFile } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import { createJournalProcessor, validateJournalRequest } from './journal-service.mjs';

const publicFiles = new Map([
  ['/', ['index.html', 'text/html; charset=utf-8']],
  ['/index.html', ['index.html', 'text/html; charset=utf-8']],
  ['/styles.css', ['styles.css', 'text/css; charset=utf-8']],
  ['/desktop-journal.css', ['desktop-journal.css', 'text/css; charset=utf-8']],
  ['/workspace.css', ['workspace.css', 'text/css; charset=utf-8']],
  ['/onboarding.css', ['onboarding.css', 'text/css; charset=utf-8']],
  ['/onboarding.js', ['onboarding.js', 'text/javascript; charset=utf-8']],
  ['/tour-preview', ['../dev/tour-preview.html', 'text/html; charset=utf-8']],
  ['/tour-preview.js', ['../dev/tour-preview.js', 'text/javascript; charset=utf-8']],
  ['/journal-detail.css', ['journal-detail.css', 'text/css; charset=utf-8']],
  ['/app.js', ['app.js', 'text/javascript; charset=utf-8']],
  ['/data.js', ['data.js', 'text/javascript; charset=utf-8']],
  ['/state.js', ['state.js', 'text/javascript; charset=utf-8']],
  ['/journal-dialogue.js', ['journal-dialogue.js', 'text/javascript; charset=utf-8']],
  ['/journal-client.js', ['journal-client.js', 'text/javascript; charset=utf-8']],
  ['/dialogs.js', ['dialogs.js', 'text/javascript; charset=utf-8']],
  ['/journal-detail.js', ['journal-detail.js', 'text/javascript; charset=utf-8']],
  ['/journal-card-details.js', ['journal-card-details.js', 'text/javascript; charset=utf-8']],
  ['/capture-form.js', ['capture-form.js', 'text/javascript; charset=utf-8']],
  ['/capture-markdown.js', ['capture-markdown.js', 'text/javascript; charset=utf-8']],
  ['/import-markdown.js', ['import-markdown.js', 'text/javascript; charset=utf-8']],
  ['/page-controls.js', ['page-controls.js', 'text/javascript; charset=utf-8']],
  ['/icons.js', ['icons.js', 'text/javascript; charset=utf-8']],
  ['/goals-client.js', ['goals-client.js', 'text/javascript; charset=utf-8']],
  ['/goal-directory.js', ['goal-directory.js', 'text/javascript; charset=utf-8']],
  ['/daily-plan-client.js', ['daily-plan-client.js', 'text/javascript; charset=utf-8']],
  ['/production-client.js', ['production-client.js', 'text/javascript; charset=utf-8']],
  ['/topic-editor.js', ['topic-editor.js', 'text/javascript; charset=utf-8']],
  ['/interactive-pages.js', ['interactive-pages.js', 'text/javascript; charset=utf-8']],
  ['/reviews-client.js', ['reviews-client.js', 'text/javascript; charset=utf-8']],
  ['/review-calendar.js', ['review-calendar.js', 'text/javascript; charset=utf-8']],
  ['/review-generation.js', ['review-generation.js', 'text/javascript; charset=utf-8']],
  ['/conversation.js', ['conversation.js', 'text/javascript; charset=utf-8']],
  ['/conversation-attachments.js', ['conversation-attachments.js', 'text/javascript; charset=utf-8']],
  ['/conversation-context.js', ['conversation-context.js', 'text/javascript; charset=utf-8']],
  ['/conversation-journal.js', ['conversation-journal.js', 'text/javascript; charset=utf-8']],
  ['/workspace-navigation.js', ['workspace-navigation.js', 'text/javascript; charset=utf-8']],
  ['/mini-calendar.js', ['mini-calendar.js', 'text/javascript; charset=utf-8']],
  ['/user-messages.js', ['user-messages.js', 'text/javascript; charset=utf-8']],
  ['/workspace-history.js', ['workspace-history.js', 'text/javascript; charset=utf-8']],
  ['/detail-back.js', ['detail-back.js', 'text/javascript; charset=utf-8']],
  ['/markdown.js', ['markdown.js', 'text/javascript; charset=utf-8']],
  ['/assets/markdown-parser.js', ['assets/markdown-parser.js', 'text/javascript; charset=utf-8']],
  ['/assets/zip-reader.js', ['assets/zip-reader.js', 'text/javascript; charset=utf-8']],
  ['/assets/capture-editor.js', ['assets/capture-editor.js', 'text/javascript; charset=utf-8']],
  ['/assets/dsh-icons.js', ['assets/dsh-icons.js', 'text/javascript; charset=utf-8']],
  ['/assets/topic-editor.js', ['assets/topic-editor.js', 'text/javascript; charset=utf-8']],
  ['/assets/topic-editor.css', ['assets/topic-editor.css', 'text/css; charset=utf-8']],
  ['/assets/scrollbars.css', ['assets/scrollbars.css', 'text/css; charset=utf-8']],
  ['/assets/siada-theme.css', ['assets/siada-theme.css', 'text/css; charset=utf-8']],
  ['/assets/siada-brand.png', ['assets/siada-brand.png', 'image/png']],
  ['/reviews.js', ['reviews.js', 'text/javascript; charset=utf-8']],
  ['/data-source.js', ['data-source.js', 'text/javascript; charset=utf-8']],
  ['/source-config.js', ['source-config.js', 'text/javascript; charset=utf-8']],
  ['/text.js', ['text.js', 'text/javascript; charset=utf-8']],
  ['/review-prose.js', ['review-prose.js', 'text/javascript; charset=utf-8']],
  ['/legacy-content.js', ['legacy-content.js', 'text/javascript; charset=utf-8']],
  ['/datasets/sample.json', ['datasets/sample.json', 'application/json']],
  ['/favicon.svg', ['favicon.svg', 'image/svg+xml']],
]);

const port = Number(process.env.PORT ?? 4173);
if (!Number.isInteger(port) || port < 0 || port > 65535) {
  throw new Error('PORT must be an integer between 0 and 65535.');
}
const processJournal = createJournalProcessor();

const server = createServer(async (request, response) => {
  const headers = {
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    'Content-Security-Policy': [
      "default-src 'self'",
      "script-src 'self'",
      "style-src 'self' 'unsafe-inline'",
      "img-src 'self' data:",
      "connect-src 'self'",
      "base-uri 'none'",
      "frame-ancestors 'none'",
      "form-action 'none'",
    ].join('; '),
  };
  const pathname = new URL(request.url, 'http://127.0.0.1').pathname;
  if (pathname === '/api/journal/judge' && request.method === 'POST') {
    const origin = request.headers.origin;
    const hosts = [`127.0.0.1:${server.address().port}`, `localhost:${server.address().port}`];
    if (!hosts.includes(request.headers.host)
      || (origin && origin !== `http://${request.headers.host}`)
      || request.headers['content-type']?.split(';')[0] !== 'application/json') {
      response.writeHead(403, headers);
      response.end('Request rejected');
      return;
    }
    const controller = new AbortController();
    response.once('close', () => { if (!response.writableEnded) controller.abort(); });
    let input;
    try {
      const chunks = [];
      let size = 0;
      for await (const chunk of request) {
        size += chunk.length;
        if (size > 524288) throw new Error('Request is too large.');
        chunks.push(chunk);
      }
      input = validateJournalRequest(JSON.parse(Buffer.concat(chunks).toString('utf8')));
    } catch {
      response.writeHead(400, { ...headers, 'Content-Type': 'application/json' });
      response.end(JSON.stringify({ error: 'Invalid journal request.' }));
      return;
    }
    try {
      const decision = await processJournal(input, { signal: controller.signal });
      if (controller.signal.aborted) return;
      response.writeHead(200, { ...headers, 'Content-Type': 'application/json' });
      response.end(JSON.stringify(decision));
    } catch {
      if (controller.signal.aborted) return;
      response.writeHead(502, { ...headers, 'Content-Type': 'application/json' });
      response.end(JSON.stringify({ error: 'Journal processing is unavailable. Please retry.' }));
    }
    return;
  }
  if (!['GET', 'HEAD'].includes(request.method)) {
    response.writeHead(405, { ...headers, Allow: 'GET, HEAD' });
    response.end('Method not allowed');
    return;
  }
  const asset = publicFiles.get(pathname);
  if (!asset) {
    response.writeHead(404, headers);
    response.end('Not found');
    return;
  }
  try {
    const body = await readFile(fileURLToPath(new URL(`../public/${asset[0]}`, import.meta.url)));
    response.writeHead(200, { ...headers, 'Content-Type': asset[1] });
    response.end(request.method === 'HEAD' ? undefined : body);
  } catch (error) {
    console.error('Unable to serve demo asset:', error.code ?? 'unknown error');
    response.writeHead(500, headers);
    response.end('Unable to serve demo asset');
  }
});

server.listen(port, '127.0.0.1', () => {
  console.log(`Siada demo ready: http://127.0.0.1:${server.address().port}`);
});
server.on('error', (error) => {
  console.error(error.code === 'EADDRINUSE'
    ? `Port ${port} is already in use. Run with PORT=4174 to choose another port.`
    : error.message);
  process.exitCode = 1;
});
for (const signal of ['SIGTERM', 'SIGINT']) {
  process.on(signal, () => server.close());
}