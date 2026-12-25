import test from 'node:test';
import assert from 'node:assert/strict';
import { attachmentMarkdown, prepareMarkdown } from '../public/import-markdown.js';
import { renderMarkdown } from '../public/markdown.js';
import { readMarkdownImages } from '../../siada_app/siada-journal.cjs';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { runInNewContext } from 'node:vm';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

test('desktop copies referenced Typora images once without prompting', async () => {
  const dir = await mkdtemp(path.join(tmpdir(), 'markdown-images-'));
  try {
    const image = path.join(dir, '图 1.png');
    const bytes = Buffer.from('89504e470d0a1a0a', 'hex');
    await writeFile(image, bytes);
    const refs = ['图%201.png', image, pathToFileURL(image).href, 'missing.png'];
    const file = plain(refs.map(ref => `![截图](<${ref}>)`).join('\n'));
    const result = await prepareMarkdown([file], unexpectedChoice,
      references => readMarkdownImages(path.join(dir, 'note.md'), references));
    assert.deepEqual(result.images, [`data:image/png;base64,${bytes.toString('base64')}`]);
    assert.equal(result.content.split('](attachment:0)').length - 1, 3);
    assert.deepEqual(result.missing, ['missing.png']);
  } finally { await rm(dir, { recursive: true, force: true }); }
});

const plain = text => new File([text], 'note.md');
test('sandboxed preload derives the IPC references from the selected file', async () => {
  let change, api;
  const calls = [];
  const electron = {
    contextBridge: { exposeInMainWorld: (_, value) => { api = value; } },
    ipcRenderer: { on() {}, invoke: (...args) => calls.push(args) },
    webUtils: { getPathForFile: file => file.name },
  };
  const bundle = await readFile(new URL('../../siada_app/journal-preload.bundle.cjs', import.meta.url), 'utf8');
  runInNewContext(bundle, {
    require: () => electron, process: { isMainFrame: true }, TextDecoder,
    document: { addEventListener(type, fn) { if (type === 'change') change = fn; } },
    window: { addEventListener() {} },
  });
  change({ isTrusted: true, target: { matches: () => true, files: [plain('![[used.png]]\n`![[unused.png]]`')] } });
  await api.markdownImages(['unrelated.png']);
  await api.markdownImages(['another.png']);
  assert.equal(calls.length, 1);
  assert.deepEqual(Array.from(calls[0][2]), ['used.png']);
});
test('literal spaces in a Typora destination reach both import and inline rendering', async () => {
  const path = '/Users/example/Library/Application Support/typora-user-images/shot.png';
  const source = `before ![shot](${path}) after\n\n\`![code](${path})\``;
  const result = await prepareMarkdown([plain(source)], unexpectedChoice, refs => {
    assert.deepEqual(refs, [path]);
    return { images: ['image-data'], refs: [[path, 0]] };
  });
  assert.equal(result.content, `before ![shot](attachment:0) after\n\n\`![code](${path})\``);
  const html = renderMarkdown(source, () => '', { renderImage: href => {
    assert.equal(href, path);
    return '<img alt="shot">';
  } });
  assert.match(html, /before <img alt="shot"> after/);
  assert.match(html, /<code>!\[code\]/);
});
const unexpectedChoice = () => { throw new Error('unexpected prompt'); };

test('converts parsed images while retaining code, titles, reference definitions and ordinary links', () => {
  const snippet = '![same](x.png "caption")';
  const source = `\`${snippet}\`\n\n\`\`\`md\n${snippet}\n\`\`\`\n\n${snippet}\n\n![other][fig]\n\n[regular][fig]\n\n[fig]: x.png`;
  assert.equal(attachmentMarkdown(source, { 'x.png': 0 }),
    source.replace(`\n\n${snippet}\n\n`, '\n\n![same](attachment:0 "caption")\n\n')
      .replace('![other][fig]', '![other](attachment:0)'));
});

test('single Markdown preserves whitespace and ignores images in code and remote references', async () => {
  const source = '  # 标题  \n\n`![[missing.png]]`\n\n```\n![missing](img.jpg)\n```\n![remote](https://example.org/a.png)\n';
  const result = await prepareMarkdown([plain('\ufeff' + source.replaceAll('\n', '\r\n'))], unexpectedChoice);
  assert.equal(result.content, source);
  assert.deepEqual(result.images, []);
});

test('reports missing assets and out-of-directory paths without prompting', async () => {
  const source = '![outside](../missing.png)\n\n![local][fig]\n\n[fig]: assets/figure.png';
  const result = await prepareMarkdown([plain(source)], unexpectedChoice);
  assert.deepEqual(result.missing, ['../missing.png', 'assets/figure.png']);
  assert.equal(result.content, source);
  assert.deepEqual(result.images, []);
});

test('validates the document size independently of the home draft', async () => {
  assert.equal((await prepareMarkdown([plain('中'.repeat(32000))], unexpectedChoice)).content.length, 32000);
  await assert.rejects(prepareMarkdown([plain('x'.repeat(32001))], unexpectedChoice), /32,000/);
  await assert.rejects(prepareMarkdown([plain('x'.repeat(512 * 1024 + 1))], unexpectedChoice), /512 KiB/);
  await assert.rejects(prepareMarkdown([new File([new Uint8Array([255])], 'bad.md')], unexpectedChoice), /UTF-8/);
});

test('desktop rejects imports exceeding the normal attachment limit', async () => {
  const dir = await mkdtemp(path.join(tmpdir(), 'markdown-limit-'));
  try {
    const names = Array.from({ length: 33 }, (_, i) => `img${i}.png`);
    await Promise.all(names.map(name => writeFile(path.join(dir, name), Buffer.from('89504e470d0a1a0a', 'hex'))));
    await assert.rejects(prepareMarkdown([plain(names.map(name => `![](${name})`).join('\n'))], unexpectedChoice,
      refs => readMarkdownImages(path.join(dir, 'note.md'), refs)), /32 张/);
  } finally { await rm(dir, { recursive: true, force: true }); }
});