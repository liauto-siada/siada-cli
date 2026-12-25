import { localImageReferences, spacedImagePaths, typoraImage, wikiImages } from './markdown.js';
import { Marked } from './assets/markdown-parser.js';

const mib = 1024 * 1024;
const formats = { png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', webp: 'image/webp' };

// Marked exposes token source but not its offsets. Probe matching occurrences
// with distinct destinations so identical examples inside code remain verbatim.
export function attachmentMarkdown(source, refs) {
  if (!Object.keys(refs).length) return source;
  const parser = new Marked({ extensions: [spacedImagePaths, wikiImages] });
  const spellings = new Map();
  parser.walkTokens(parser.lexer(source), token => {
    const image = ['image', 'wikiImage'].includes(token.type) ? token : typoraImage(token);
    if (image && Object.hasOwn(refs, image.href)) {
      const alt = image.text.replace(/[\\[\]]/g, '\\$&');
      const title = token.title ? ` "${token.title.replace(/["\\]/g, '\\$&')}"` : '';
      spellings.set(token.raw.trimEnd(), `![${alt}](attachment:${refs[image.href]}${title})`);
    }
  });
  if (!spellings.size) return source;
  const candidates = [];
  for (const [raw, replacement] of spellings) {
    // Container lexers remove blockquote prefixes and list indentation from
    // multiline tokens. Match those physical prefixes in the original text.
    const pattern = raw.split('\n').map(line => line.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'))
      .join('\\n[> \\t]*');
    for (const match of source.matchAll(new RegExp(pattern, 'g'))) {
      candidates.push({ start: match.index, end: match.index + match[0].length, replacement });
    }
  }
  candidates.sort((a, b) => a.start - b.start || b.end - a.end);
  const prefix = `journal-import-probe:${crypto.randomUUID()}:`;
  let end = 0, probe = '';
  const matches = [];
  for (const item of candidates) {
    if (item.start < end) continue;
    probe += source.slice(end, item.start) + `![image](${prefix}${matches.length})`;
    matches.push(item);
    end = item.end;
  }
  probe += source.slice(end);
  const actual = new Set();
  parser.walkTokens(parser.lexer(probe), token => {
    if (token.type === 'image' && token.href.startsWith(prefix)) actual.add(Number(token.href.slice(prefix.length)));
  });
  end = 0;
  let result = '';
  for (const [index, match] of matches.entries()) {
    if (!actual.has(index)) continue;
    result += source.slice(end, match.start) + match.replacement;
    end = match.end;
  }
  return result + source.slice(end);
}

function documentData(content, images, refs, missing) {
  const markdown = attachmentMarkdown(content, refs);
  if (markdown.length > 32000) throw new Error('随手记正文最多 32,000 字符。');
  return { content: markdown, images, missing };
}

function indexFile(index, path, file) {
  path = path.normalize('NFC');
  if (path.split('/').some(part => !part || part === '.' || part === '..' || part.includes('\\'))) {
    throw new Error('导入目录包含无效路径。');
  }
  if (index.has(path)) throw new Error(`存在重复路径：${path}`);
  index.set(path, file);
}

async function prepare(index, choose, localImages) {
  const docs = [...index.keys()].filter(path => /\.md$/i.test(path));
  if (!docs.length) throw new Error('没有找到 Markdown 文档。');
  const path = docs.length === 1 ? docs[0] : await choose('选择要保存的文档', docs);
  const doc = index.get(path);
  if (doc.size > 512 * 1024) throw new Error('Markdown 源文件最多 512 KiB。');
  let content;
  const bytes = await (await doc.read()).arrayBuffer();
  try { content = new TextDecoder('utf-8', { fatal: true }).decode(bytes).replace(/\r\n?/g, '\n'); }
  catch { throw new Error('请使用 UTF-8 编码的 Markdown 文件。'); }
  if (!content.trim()) throw new Error('正文不能为空。');

  const refs = localImageReferences(content);
  if (localImages && refs.size) {
    const local = await localImages([...refs.keys()]);
    const imageRefs = Object.fromEntries(local.refs);
    const missing = [...refs.keys()].filter(ref => !Object.hasOwn(imageRefs, ref));
    return documentData(content, local.images, imageRefs, missing);
  }
  const paths = [];
  let total = 0;
  const imageRefs = Object.create(null);
  const missing = [];
  for (const [href, type] of refs) {
    let name;
    try { name = decodeURIComponent(href.split(/[?#]/)[0]).normalize('NFC'); } catch { name = ''; }
    const parts = path.split('/').slice(0, -1);
    if (!name || /^(?:\/|[a-z]+:)|\\/i.test(name)) { missing.push(href); continue; }
    for (const part of name.split('/')) {
      if (part === '..') {
        if (!parts.length) { name = ''; break; }
        parts.pop();
      } else if (part && part !== '.') parts.push(part);
    }
    let target = parts.join('/');
    if (type === 'wikiImage' && name && !name.includes('/') && !index.has(target)) {
      const matches = [...index.keys()].filter(key => key.split('/').at(-1) === name);
      if (matches.length) target = matches.length === 1 ? matches[0] : await choose(`选择 ${name} 对应的图片`, matches);
    }
    if (!name || !index.has(target) || !Object.hasOwn(formats, target.split('.').at(-1).toLowerCase())) {
      missing.push(href); continue;
    }
    if (!paths.includes(target)) {
      const { size } = index.get(target);
      if (!size) { missing.push(href); continue; }
      if (paths.length >= 32 || size > 16 * mib || total + size > 64 * mib)
        throw new Error('随手记最多 32 张图片，单张最多 16 MiB，合计最多 64 MiB。');
      paths.push(target);
      total += size;
    }
    imageRefs[href] = paths.indexOf(target);
  }
  const images = [];
  for (const key of paths) {
    const data = await index.get(key).read();
    const blob = data.slice(0, data.size, formats[key.split('.').at(-1).toLowerCase()]);
    images.push(await new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result);
      reader.onerror = () => reject(new Error(`图片读取失败：${key}`));
      reader.readAsDataURL(blob);
    }));
  }
  return documentData(content, images, imageRefs, missing);
}

export async function prepareMarkdown(files, choose, readLocalImages) {
  const index = new Map();
  const first = files[0];
  if (files.length === 1 && !first.webkitRelativePath && /\.zip$/i.test(first.name)) {
    if (first.size > 64 * mib) throw new Error('ZIP 文件最多 64 MiB。');
    const { ZipReader, BlobReader } = await import('./assets/zip-reader.js');
    const zip = new ZipReader(new BlobReader(first), { useWebWorkers: false, checkSignature: true });
    try {
      let count = 0, total = 0;
      for await (const entry of zip.getEntriesGenerator()) {
        total += entry.uncompressedSize;
        if (++count > 4096 || total > 256 * mib) throw new Error('ZIP 超过 4096 个条目或解压后超过 256 MiB。');
        if (entry.directory || entry.filename.startsWith('__MACOSX/')) continue;
        indexFile(index, entry.filename, { size: entry.uncompressedSize, async read() {
          let size = 0;
          const chunks = [];
          await entry.getData(new WritableStream({ write(chunk) {
            size += chunk.byteLength;
            if (size > entry.uncompressedSize) throw new Error('ZIP 条目大小无效。');
            chunks.push(chunk);
          } }));
          return new Blob(chunks);
        } });
      }
      return await prepare(index, choose);
    } finally { await zip.close(); }
  }
  if (files.length > 4096) throw new Error('请选择包含不超过 4096 个文件的目录。');
  for (const file of files) {
    const key = file.webkitRelativePath?.split('/').slice(1).join('/') || file.name;
    indexFile(index, key, { size: file.size, read: () => file });
  }
  return prepare(index, choose, files.length === 1 && !first.webkitRelativePath && readLocalImages
    ? readLocalImages : undefined);
}