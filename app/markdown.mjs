// Summaries come from Claude as Markdown. This reads the little of it they
// use (server.py's SUMMARY_SYSTEM asks for it) into blocks and inline parts,
// which app.mjs builds from text nodes: nothing in a summary becomes HTML.
//
// Blocks: {type: 'p' | 'h', inline}, {type: 'ul' | 'ol', items: [{inline,
// children: [blocks]}]}, {type: 'hr'}. Inline parts: {type: 'text' | 'code',
// text}, {type: 'strong' | 'em', children}, and {type: 'time', text,
// seconds} for a moment in the video written as [4:05] or [1:02:30].

const LIST_ITEM = /^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$/;
const HEADING = /^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$/;
const RULE = /^\s{0,3}([-*_])(\s*\1){2,}\s*$/;

export function parseMarkdown(text) {
  const lines = String(text ?? '').replace(/\r\n?/g, '\n').split('\n');
  const blocks = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      i++;
    } else if (HEADING.test(line)) {
      blocks.push({ type: 'h', inline: parseInline(HEADING.exec(line)[1]) });
      i++;
    } else if (RULE.test(line)) {
      blocks.push({ type: 'hr' });
      i++;
    } else if (LIST_ITEM.test(line)) {
      let list;
      [list, i] = parseList(lines, i, LIST_ITEM.exec(line)[1].length);
      blocks.push(list);
    } else {
      const paragraph = [];
      while (i < lines.length && lines[i].trim() && !HEADING.test(lines[i]) && !LIST_ITEM.test(lines[i]) && !RULE.test(lines[i])) {
        paragraph.push(lines[i].trim().replace(/^>\s?/, ''));
        i++;
      }
      blocks.push({ type: 'p', inline: parseInline(paragraph.join(' ')) });
    }
  }
  return blocks;
}

// A list whose items start `indent` spaces in, from lines[i]; items indented
// further make a list in the item before. Returns [list, the next line].
function parseList(lines, i, indent) {
  const type = /\d/.test(LIST_ITEM.exec(lines[i])[2]) ? 'ol' : 'ul';
  const items = []; // {text, children}: its lines, joined
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      // A blank line between items keeps the list going.
      let next = i + 1;
      while (next < lines.length && !lines[next].trim()) next++;
      const item = LIST_ITEM.exec(lines[next] ?? '');
      if (!item || item[1].length < indent) break;
      i = next;
      continue;
    }
    const item = LIST_ITEM.exec(line);
    const depth = item ? item[1].length : line.length - line.trimStart().length;
    if (depth < indent || (!item && depth === indent)) break;
    if (item && depth > indent) {
      let child;
      [child, i] = parseList(lines, i, depth);
      if (!items.length) items.push({ text: '', children: [] });
      items.at(-1).children.push(child);
    } else if (item) {
      items.push({ text: item[3], children: [] });
      i++;
    } else if (items.length) {
      // A line of the item before, wrapped.
      items.at(-1).text += ` ${line.trim()}`;
      i++;
    } else {
      break;
    }
  }
  return [{ type, items: items.map(({ text, children }) => ({ inline: parseInline(text), children })) }, i];
}

const TIME = '(?:\\d{1,2}:)?\\d{1,2}:\\d{2}';
// **strong**, `code`, [4:05] (or a range, [4:05–6:10], linked at its start),
// [a link](address) (its text only), *em*.
const INLINE = new RegExp(
  `\\*\\*(.+?)\\*\\*|\`([^\`]+)\`|\\[(${TIME})(?:\\s*[-–]\\s*${TIME})?\\]|\\[([^\\]]+)\\]\\([^)]*\\)|\\*(?=\\S)([^*]+?)\\*`,
  'g',
);

export function parseInline(text) {
  const parts = [];
  const add = (part) => {
    const last = parts.at(-1);
    if (part.type === 'text' && last?.type === 'text') last.text += part.text;
    else if (part.type !== 'text' || part.text) parts.push(part);
  };
  let at = 0;
  for (const match of text.matchAll(INLINE)) {
    add({ type: 'text', text: text.slice(at, match.index) });
    const [whole, strong, code, time, link, em] = match;
    if (strong !== undefined) add({ type: 'strong', children: parseInline(strong) });
    else if (code !== undefined) add({ type: 'code', text: code });
    else if (time !== undefined) add({ type: 'time', text: whole.slice(1, -1), seconds: seconds(time) });
    else if (link !== undefined) parseInline(link).forEach(add);
    else add({ type: 'em', children: parseInline(em) });
    at = match.index + whole.length;
  }
  add({ type: 'text', text: text.slice(at) });
  return parts;
}

// 4:05 -> 245, 1:02:30 -> 3750.
export function seconds(time) {
  return time.split(':').reduce((total, part) => total * 60 + Number(part), 0);
}

// 245 -> 4:05, 3750 -> 1:02:30: as server.py's clock.
export function clock(total) {
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const rest = String(Math.floor(total % 60)).padStart(2, '0');
  return hours ? `${hours}:${String(minutes).padStart(2, '0')}:${rest}` : `${minutes}:${rest}`;
}
