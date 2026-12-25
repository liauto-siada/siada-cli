import test from 'node:test';
import assert from 'node:assert/strict';
import { renderProse, proseErrors } from '../public/review-prose.js';
import { legacyMarkdown } from '../public/legacy-content.js';

test('free prose renders headings, nested lists, quotes and tables without fixed event boundaries', () => {
  const content = '# 一天\n\n两件事放在同一段。\n\n- 感受\n  - 细节\n\n> 原话\n\n| A | B |\n|---|---|\n| 1 | 2 |';
  assert.deepEqual(proseErrors(content), []);
  const html = renderProse(content);
  for (const tag of ['<h1>', '<ul>', '<blockquote>', '<table>']) assert.ok(html.includes(tag));
  assert.ok(!html.includes('data-block-id'));
});

test('unsafe HTML, remote images and executable links stay inert while valid source links work', () => {
  const html = renderProse('<script>alert(1)</script>\n\n[x](javascript:alert)\n\n![image](https://example.invalid/x)\n\n[原文](#journal/7)', [7]);
  assert.ok(!html.includes('<script>') && !html.includes('<img') && !html.includes('href="javascript'));
  assert.ok(html.includes('href="#journal/7"'));
  assert.ok(proseErrors('[来源](#journal/8)', [7]).length);
});

test('legacy content conversion preserves text and rejects unknown types', () => {
  assert.equal(legacyMarkdown('自然的正文'), '自然的正文');
  const text = legacyMarkdown({ title: '过去的理解', summary: '概述', blocks: [
    { type: 'quote', heading: '原话', text: '用户的话' },
    { type: 'comparison', heading: '两次', beforeLabel: '之前', before: 'A', afterLabel: '现在', after: 'B' },
    { type: 'table', heading: '反馈', columns: ['项目', '结果'], rows: [['A', '有效']] },
  ] });
  assert.ok(text.includes('> 用户的话') && text.includes('**之前**') && text.includes('| 项目 | 结果 |'));
  assert.throws(() => legacyMarkdown({ title: 'X', summary: 'Y', blocks: [{ type: 'unknown' }] }));
});
