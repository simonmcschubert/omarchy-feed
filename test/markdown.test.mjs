import assert from 'node:assert/strict';
import { test } from 'node:test';
import { clock, parseInline, parseMarkdown, seconds } from '../app/markdown.mjs';

const text = (value) => ({ type: 'text', text: value });

test('a summary as Claude writes it: paragraph, heading, list with times', () => {
  const summary = [
    'The video explains **transcripts**.',
    '',
    '### Key points',
    '- [0:12] Captions come *first*',
    '- [1:02:30] Then the `summary`',
  ].join('\n');
  assert.deepEqual(parseMarkdown(summary), [
    { type: 'p', inline: [text('The video explains '), { type: 'strong', children: [text('transcripts')] }, text('.')] },
    { type: 'h', inline: [text('Key points')] },
    {
      type: 'ul',
      items: [
        { inline: [{ type: 'time', text: '0:12', seconds: 12 }, text(' Captions come '), { type: 'em', children: [text('first')] }], children: [] },
        { inline: [{ type: 'time', text: '1:02:30', seconds: 3750 }, text(' Then the '), { type: 'code', text: 'summary' }], children: [] },
      ],
    },
  ]);
});

test('lines of a paragraph join; numbered, nested and loose lists', () => {
  const blocks = parseMarkdown('One\nparagraph.\n\n1. First\n   still first\n2. Second\n   - inner\n\n3. Third\nAfter.');
  assert.deepEqual(blocks[0], { type: 'p', inline: [text('One paragraph.')] });
  assert.equal(blocks[1].type, 'ol');
  assert.deepEqual(blocks[1].items.map((item) => item.inline), [[text('First still first')], [text('Second')], [text('Third')]]);
  assert.deepEqual(blocks[1].items[1].children, [{ type: 'ul', items: [{ inline: [text('inner')], children: [] }] }]);
  assert.deepEqual(blocks[2], { type: 'p', inline: [text('After.')] });
});

test('times in a range link to their start; links keep their text only', () => {
  assert.deepEqual(parseInline('See [4:05–6:10] and [the docs](https://example.com/x).'), [
    text('See '),
    { type: 'time', text: '4:05–6:10', seconds: 245 },
    text(' and the docs.'),
  ]);
});

test('HTML in a summary stays text', () => {
  assert.deepEqual(parseMarkdown('<img src=x onerror=alert(1)> **<b>**'), [
    { type: 'p', inline: [text('<img src=x onerror=alert(1)> '), { type: 'strong', children: [text('<b>')] }] },
  ]);
});

test('rules, quotes and stray asterisks', () => {
  assert.deepEqual(parseMarkdown('> Quoted\n\n---\n\n2 * 3 = 6'), [
    { type: 'p', inline: [text('Quoted')] },
    { type: 'hr' },
    { type: 'p', inline: [text('2 * 3 = 6')] },
  ]);
});

test('clock and seconds turn into each other', () => {
  for (const [time, total] of [['0:07', 7], ['4:05', 245], ['1:02:30', 3750]]) {
    assert.equal(seconds(time), total);
    assert.equal(clock(total), time);
  }
});
