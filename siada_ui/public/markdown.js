import { Marked } from './assets/markdown-parser.js';
import { escapeText } from './text.js';

/** Render model text with GFM, escaping HTML and delegating every URI to the host. */
export const wikiImages = {
  name: 'wikiImage', level: 'inline',
  start(source) { return source.indexOf('![['); },
  tokenizer(source) {
    const match = /^!\[\[([^\]|\n]+)(?:\|([^\]\n]*))?\]\]/.exec(source);
    if (match) return { type: 'wikiImage', raw: match[0], href: match[1], text: match[2] || match[1] };
  },
};

// Typora accepts unquoted local image destinations containing literal spaces.
export const spacedImagePaths = {
  name: 'spacedImagePath', level: 'inline',
  start(source) { return source.indexOf('!['); },
  tokenizer(source) {
    const match = /^!\[([^\]\n]*)\]\(((?:[^()<>"\r\n]|\([^()\r\n]*\))*?\.(?:png|jpe?g|webp))\)/i.exec(source);
    if (!match || !match[2].includes(' ') || /^\s|^(?:https?:|\/\/)/i.test(match[2])) return;
    return { type: 'image', raw: match[0], href: match[2], text: match[1] };
  },
};

// Typora may serialize a resized image as a standalone HTML tag.
export function typoraImage(token) {
  if (token.type !== 'html' || !/^<img\s[^<>]+\/?>$/i.test(token.raw.trim())) return null;
  const template = document.createElement('template');
  template.innerHTML = token.raw.trim();
  const image = template.content.firstElementChild;
  const href = image?.getAttribute('src');
  return href ? { href, text: image.getAttribute('alt') || '' } : null;
}

export function localImageReferences(content) {
  const parser = new Marked({ extensions: [spacedImagePaths, wikiImages] });
  const refs = new Map();
  parser.walkTokens(parser.lexer(content), token => {
    const image = ['image', 'wikiImage'].includes(token.type) ? token : typoraImage(token);
    if (image && !/^(?:https?:|\/\/)/i.test(image.href)) refs.set(image.href, token.type);
  });
  return refs;
}

export function renderMarkdown(source, referenceLink, { headingOffset = 0, copyCode = false, renderImage, journal = false, inline = false } = {}) {
  const parser = new Marked({
    gfm: true,
    breaks: true,
    async: false,
    renderer: {
      html(token) {
        const image = renderImage && typoraImage(token);
        return image ? renderImage(image.href, image.text) : escapeText(token.text);
      },
      link({ href, text, tokens }) {
        return referenceLink(href, text, this.parser.parseInline(tokens));
      },
      // Images remain explicit references instead of fetching arbitrary remote content.
      image({ href, text }) { return (renderImage || referenceLink)(href, text); },
      code({ text, lang }) {
        const language = lang?.match(/\S+/)?.[0];
        const attributes = language ? ` class="language-${escapeText(language)}"` : '';
        if (!copyCode) return `<pre><code${attributes}>${escapeText(text)}</code></pre>\n`;
        return `<div class="conversation-code"><button type="button" class="text-button" data-action="ac-copy-code">复制代码</button><pre><code${attributes}>${escapeText(text)}</code></pre></div>\n`;
      },
      heading({ depth, tokens, tocIndex }) {
        const level = Math.min(depth + headingOffset, 6);
        const target = tocIndex === undefined ? '' : ` data-toc-heading="${tocIndex}" tabindex="-1"`;
        return `<h${level}${target}>${this.parser.parseInline(tokens)}</h${level}>\n`;
      },
      table(token) {
        const header = token.header.map((cell) => this.tablecell(cell)).join('');
        const body = token.rows.map((row) =>
          `<tr>${row.map((cell) => this.tablecell(cell)).join('')}</tr>`).join('');
        return `<div class="conversation-table" role="region" aria-label="表格" tabindex="0"><table><thead><tr>${header}</tr></thead><tbody>${body}</tbody></table></div>`;
      },
    },
  });
  if (renderImage) parser.use({ extensions: [spacedImagePaths, { ...wikiImages, renderer(token) {
    return renderImage(token.href, token.text);
  } }] });
  if (!journal) return inline ? parser.parseInline(source) : parser.parse(source);
  const tokens = parser.lexer(source);
  parser.walkTokens(tokens, token => {
    if (token.type === 'list_item' && !token.task && /^\[([ xX])\]$/.test(token.text.trim())
        && token.tokens.length === 1 && ['paragraph', 'text'].includes(token.tokens[0].type)) {
      token.tokens[0].tokens = [{ type: 'checkbox', checked: token.text.trim().toLowerCase() === '[x]' }];
    }
  });
  const markers = tokens.filter(token => token.type === 'paragraph' && /^\[toc\]$/i.test(token.raw.trim()));
  if (markers.length) {
    const headings = tokens.filter(token => token.type === 'heading');
    const minimum = Math.min(...headings.map(token => token.depth));
    const items = headings.map((token, index) => {
      token.tocIndex = index;
      return `<li data-depth="${token.depth - minimum}"><button type="button" data-action="journal-toc" data-value="${index}">${escapeText(token.text)}</button></li>`;
    }).join('');
    parser.use({ extensions: [{ name: 'journalToc', renderer() {
      return items ? `<nav class="journal-toc" aria-label="目录"><strong>目录</strong><ul>${items}</ul></nav>` : '';
    } }] });
    for (const marker of markers) marker.type = 'journalToc';
  }
  return parser.parser(tokens);
}