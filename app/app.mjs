// Feed: the three views (Feed, Reader, Settings) and the sync. The server
// fetches; this page cleans each new article (clean.mjs) and posts it back.
// Videos open in the reader too, with their transcript and summary.
import { cleanArticle } from './clean.mjs';
import { clock, parseMarkdown } from './markdown.mjs';
import { startUpdates } from './update.mjs';

const state = {
  sources: [],
  items: [],
  dataDir: '',
  keepReadDays: 30,
  readerStyle: null, // Settings > Reader: one of READER_STYLES
  templates: [], // Settings > Summaries: {id, name, prompt}
  // Claude Code's summaries: on (for new videos), claude (found), template
  // (the default's id), waiting (videos), running, working (a video's id),
  // error (of the last one), model.
  summaries: { on: false, claude: false, template: null, waiting: 0, running: false, working: null, error: '', model: '' },
  editing: null, // the template being edited in Settings: {id (null: a new one), name, prompt}
  pickedTemplate: null, // the reader's template for the next summary; null: the default
  view: 'feed', // feed | reader | settings
  show: 'unread', // unread | all
  source: 0, // 0: all sources
  selected: 0,
  reader: null, // the open article or video, with its content
  feedScroll: 0,
  syncing: false,
  adding: false,
  status: '',
  updatedLine: '', // "Updated 10:42", from the last sync
};

const $ = (id) => document.getElementById(id);
const main = $('main');
let updates = null; // the update button and the channel in Settings (update.mjs)

// --- server -------------------------------------------------------------------------

async function api(method, path, body) {
  let response;
  try {
    response = await fetch(path, {
      method,
      headers: body ? { 'Content-Type': 'application/json' } : {},
      body: body ? JSON.stringify(body) : undefined,
    });
  } catch {
    // Unless it restarts with a release: then the page reloads from the new one.
    if (!updates?.restarting()) banner("Feed's server has stopped. Close this window and open Feed again.");
    throw new Error('The server has stopped');
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
  return data;
}

async function load() {
  const data = await api('GET', '/api/state');
  state.sources = data.sources;
  state.items = data.items;
  state.dataDir = data.dataDir;
  state.keepReadDays = data.keepReadDays;
  state.templates = data.templates;
  state.summaries = data.summaries;
  if (!state.templates.some((t) => t.id === state.pickedTemplate)) state.pickedTemplate = null;
  // Only this page changes the style, so the server's copy is read once.
  if (!state.readerStyle) {
    state.readerStyle = savedStyle = data.readerStyle;
    applyReaderStyle();
  }
  if (state.source && !state.sources.some((s) => s.id === state.source)) state.source = 0;
}

// Keeps the server running while this window is open; it stops soon after
// the window closes.
setInterval(() => api('GET', '/api/ping').catch(() => {}), 30_000);
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) api('GET', '/api/ping').catch(() => {});
});
addEventListener('pagehide', () => navigator.sendBeacon('/api/bye'));

// --- sync -----------------------------------------------------------------------------

async function sync() {
  if (state.syncing) return;
  state.syncing = true;
  setStatus('Syncing…');
  try {
    await api('POST', '/api/sync');
    await load();
    render();
    await cleanPending();
    await load();
    await refreshReader();
    setStatus(updated());
  } catch (error) {
    setStatus(error.message);
  } finally {
    state.syncing = false;
    render();
  }
  watchSummaries();
}

// An article opened while it was still being saved shows its text once
// the sync has saved it; a video, its transcript and summary once they
// come. True when the reader has something new to show.
async function refreshReader() {
  if (state.view !== 'reader') return false;
  const open = state.reader;
  const item = state.items.find((i) => i.id === open.id);
  if (!item) return false;
  let fresh;
  if (open.kind === 'video') {
    fresh = await api('GET', `/api/items/${item.id}`);
    if (VIDEO_FIELDS.every((key) => JSON.stringify(fresh[key]) === JSON.stringify(open[key]))) return false;
  } else {
    if (open.state === 'ready' || item.state === open.state) return false;
    fresh = item.state === 'ready' ? await api('GET', `/api/items/${item.id}`) : item;
  }
  // Unless another item was opened in the meantime.
  if (state.view !== 'reader' || state.reader !== open) return false;
  state.reader = fresh;
  return true;
}

const VIDEO_FIELDS = ['transcript', 'transcript_error', 'summary', 'summary_template', 'summary_error', 'summary_state'];

// While Claude Code summarizes videos, the status line counts them, the feed
// shows which wait, and the reader shows a summary once it is made.
let watching = false;
async function watchSummaries() {
  if (watching) return;
  watching = true;
  try {
    while (state.summaries.running) {
      await new Promise((resolve) => setTimeout(resolve, 3000));
      if (state.syncing || state.adding) continue; // they load and render themselves
      const before = summaryStates();
      await load();
      const changed = (await refreshReader()) || summaryStates() !== before;
      setStatus(updated(true));
      // Settings would lose what is typed in it.
      if (changed && state.view !== 'settings') render();
    }
  } catch {
    // The server has stopped; api() says so.
  } finally {
    watching = false;
  }
}

function summaryStates() {
  return `${state.summaries.working}:${state.items.map((i) => i.summary_state).join()}`;
}

// Cleans the articles the server downloaded, three at a time.
async function cleanPending() {
  const { items } = await api('GET', '/api/pending');
  if (!items.length) return;
  let done = 0;
  const queue = [...items];
  const work = async () => {
    while (queue.length) {
      const item = queue.shift();
      let body;
      try {
        const raw = await api('GET', `/api/raw/${item.id}`);
        const doc = new DOMParser().parseFromString(raw.html, 'text/html');
        body = cleanArticle(doc, item);
        if (!body.html.trim()) body = { error: 'No article text found' };
      } catch (error) {
        body = { error: `Cleanup failed: ${error.message}` };
      }
      await api('POST', `/api/items/${item.id}/content`, body).catch(() => {});
      setStatus(`Saving articles ${++done}/${items.length}`);
    }
  };
  await Promise.all([work(), work(), work()]);
}

// --- actions --------------------------------------------------------------------------

function visible() {
  return state.items.filter((i) => (state.show === 'all' || !i.read_at) && (!state.source || i.source_id === state.source));
}

function sourceOf(item) {
  return state.sources.find((s) => s.id === item.source_id);
}

async function openItem(item) {
  if (!item) return;
  state.feedScroll = scrollY;
  let full = item;
  if (item.state === 'ready' || item.kind === 'video') {
    try {
      full = await api('GET', `/api/items/${item.id}`);
    } catch (error) {
      toast(error.message);
      return;
    }
  }
  state.reader = full;
  state.view = 'reader';
  render();
  scrollTo(0, 0);
}

async function openUrl(url) {
  try {
    const { opened_in } = await api('POST', '/api/open', { url });
    toast(`Opening in ${opened_in || 'the browser'}…`);
  } catch (error) {
    toast(error.message);
  }
}

// The video's address at a moment in it, as YouTube takes it.
function atTime(url, seconds) {
  const address = new URL(url);
  address.searchParams.set('t', `${seconds}s`);
  return address.href;
}

// Asks for a summary of the open video with the template picked in the
// reader; it is made next.
async function summarize(item) {
  if (!canSummarize(item)) return;
  try {
    await api('POST', `/api/items/${item.id}/summarize`, { template: state.pickedTemplate ?? state.summaries.template });
    await load();
    await refreshReader();
  } catch (error) {
    toast(error.message, 6000);
  }
  render();
  watchSummaries();
}

function canSummarize(item) {
  return item?.kind === 'video' && item.transcript && item.summary_state !== 'waiting'
    && state.summaries.claude && state.templates.length > 0;
}

async function saveSettings(body) {
  try {
    await api('POST', '/api/settings', body);
    await load();
  } catch (error) {
    toast(error.message);
  }
  render();
  watchSummaries();
}

async function saveTemplate() {
  const { id, name, prompt } = state.editing;
  try {
    await api('POST', id ? `/api/templates/${id}` : '/api/templates', { name, prompt });
    state.editing = null;
    await load();
  } catch (error) {
    toast(error.message, 6000);
  }
  render();
}

async function removeTemplate(template) {
  if (!confirm(`Remove the template ${template.name}?`)) return;
  try {
    await api('DELETE', `/api/templates/${template.id}`);
    if (state.editing?.id === template.id) state.editing = null;
    await load();
  } catch (error) {
    toast(error.message);
  }
  render();
}

async function setRead(item, read) {
  try {
    await api('POST', `/api/items/${item.id}/read`, { read });
  } catch (error) {
    toast(error.message);
    return;
  }
  const stamp = read ? Math.floor(Date.now() / 1000) : null;
  for (const i of [item, state.items.find((x) => x.id === item.id), state.reader?.id === item.id && state.reader]) {
    if (i) i.read_at = stamp;
  }
  render();
}

async function markAllRead() {
  const ids = visible().filter((i) => !i.read_at).map((i) => i.id);
  if (!ids.length || !confirm(`Mark ${ids.length} ${ids.length === 1 ? 'item' : 'items'} as read?`)) return;
  try {
    await api('POST', '/api/read', { ids });
    await load();
  } catch (error) {
    toast(error.message);
  }
  render();
}

async function addSource(address) {
  state.adding = true;
  render();
  try {
    const result = await api('POST', '/api/sources', { url: address });
    await cleanPending();
    await load();
    setStatus(updated());
    toast(`Added ${result.source.title}`);
    state.adding = false;
    render();
    watchSummaries();
    return true;
  } catch (error) {
    state.adding = false;
    render();
    toast(error.message, 6000);
    return false;
  }
}

async function removeSource(source) {
  if (!confirm(`Remove ${source.title} and its items?`)) return;
  try {
    await api('DELETE', `/api/sources/${source.id}`);
    await load();
  } catch (error) {
    toast(error.message);
  }
  render();
}

// style.css sets the reader in the style named on <html>.
function applyReaderStyle() {
  document.documentElement.dataset.reader = state.readerStyle;
}

// Saves one choice at a time, in the order they were made. A failed save
// goes back to the last saved style, unless a newer choice follows it.
let savedStyle = null;
let saving = Promise.resolve();
let choices = 0;
function setReaderStyle(style) {
  const choice = ++choices;
  state.readerStyle = style;
  applyReaderStyle();
  saving = saving.then(async () => {
    try {
      await api('POST', '/api/settings', { readerStyle: style });
      savedStyle = style;
    } catch (error) {
      if (choice !== choices) return;
      state.readerStyle = savedStyle;
      applyReaderStyle();
      toast(error.message);
      render();
    }
  });
}

function show(view) {
  if (view === 'feed' && state.view === 'reader') {
    state.view = 'feed';
    render();
    scrollTo(0, state.feedScroll);
    return;
  }
  state.view = view;
  render();
  scrollTo(0, 0);
}

// --- rendering ------------------------------------------------------------------------

function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value == null || value === false) continue;
    if (key.startsWith('on')) el.addEventListener(key.slice(2), value);
    else if (key === 'class') el.className = value;
    else el.setAttribute(key, value === true ? '' : value);
  }
  el.append(...children.flat().filter((c) => c != null && c !== false));
  return el;
}

function render() {
  const unread = state.items.filter((i) => !i.read_at).length;
  document.title = unread ? `Feed (${unread})` : 'Feed';
  $('nav').replaceChildren(
    h('button', { class: state.view !== 'settings' ? 'tab active' : 'tab', onclick: () => show('feed'), title: 'Ctrl+1' }, 'Feed', unread ? h('span', { class: 'count' }, String(unread)) : null),
    h('button', { class: state.view === 'settings' ? 'tab active' : 'tab', onclick: () => show('settings'), title: 'Ctrl+2' }, 'Settings'),
  );
  $('sync').disabled = state.syncing;
  $('status').textContent = state.status;
  if (state.view === 'feed') renderFeed();
  else if (state.view === 'reader') renderReader();
  else renderSettings();
}

// "Updated 10:42", how many sources failed in their last sync, and the
// videos Claude Code is summarizing. `again` keeps the time of the sync.
function updated(again = false) {
  if (!again || !state.updatedLine) {
    const time = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    const failed = state.sources.filter((s) => s.error).length;
    state.updatedLine = `Updated ${time}` + (failed ? ` · ${failed} ${failed === 1 ? 'source' : 'sources'} failed` : '');
  }
  const { claude, running, waiting, error } = state.summaries;
  if (claude && running && waiting) return `${state.updatedLine} · summarizing ${waiting} ${waiting === 1 ? 'video' : 'videos'}`;
  if (claude && error && waiting) return `${state.updatedLine} · a summary failed`;
  return state.updatedLine;
}

function setStatus(text) {
  state.status = text;
  $('status').textContent = text;
}

function renderFeed() {
  const items = visible();
  state.selected = Math.max(0, Math.min(state.selected, items.length - 1));
  const unreadHere = items.filter((i) => !i.read_at).length;
  const toolbar = h(
    'div',
    { class: 'toolbar' },
    h('div', { class: 'switch' },
      h('button', { class: state.show === 'unread' ? 'on' : '', onclick: () => { state.show = 'unread'; render(); }, title: 'u' }, 'Unread'),
      h('button', { class: state.show === 'all' ? 'on' : '', onclick: () => { state.show = 'all'; render(); }, title: 'u' }, 'All'),
    ),
    state.sources.length > 1
      ? h('select', { 'aria-label': 'Source', onchange: (e) => { state.source = Number(e.target.value); state.selected = 0; render(); } },
          h('option', { value: '0' }, 'All sources'),
          state.sources.map((s) => h('option', { value: String(s.id), selected: s.id === state.source }, s.title)))
      : null,
    h('span', { class: 'grow' }),
    h('button', { onclick: markAllRead, disabled: !unreadHere }, 'Mark all read'),
  );

  let body;
  if (!state.sources.length) {
    body = h('div', { class: 'empty' },
      h('p', {}, 'No sources yet.'),
      h('p', { class: 'muted' }, 'Add a YouTube channel, a Substack or any site with an RSS feed in ', h('a', { href: '#', onclick: (e) => { e.preventDefault(); show('settings'); } }, 'Settings'), ' (Ctrl+2).'));
  } else if (!items.length) {
    body = h('div', { class: 'empty' }, h('p', {}, state.show === 'unread' ? 'Nothing unread.' : 'No items yet.'),
      h('p', { class: 'muted' }, state.syncing ? 'Syncing…' : 'Press r to sync.'));
  } else {
    body = h('ul', { class: 'items' }, items.map((item, index) => feedRow(item, index)));
  }
  main.replaceChildren(toolbar, body, h('p', { class: 'hint' }, 'j/k move · enter open · m read · u unread/all · r sync'));
  main.querySelector('.items .selected')?.scrollIntoView({ block: 'nearest' });
}

function feedRow(item, index) {
  const source = sourceOf(item);
  const flag = item.kind === 'video'
    ? (item.summary_state === 'waiting' && state.summaries.claude ? h('span', { class: 'flag' }, 'summarizing') : null)
    : item.state === 'failed' ? h('span', { class: 'flag bad', title: item.error || '' }, 'not saved')
    : item.state !== 'ready' ? h('span', { class: 'flag' }, 'saving')
    : null;
  return h(
    'li',
    {
      class: ['item', item.read_at ? 'read' : '', index === state.selected ? 'selected' : ''].join(' ').trim(),
      onclick: () => { state.selected = index; openItem(item); },
    },
    h('span', { class: item.kind === 'video' ? 'kind video' : 'kind', 'aria-label': item.kind }, item.kind === 'video' ? '▶' : '¶'),
    h('span', { class: 'title' }, item.title),
    flag,
    h('span', { class: 'meta' }, `${source ? source.title : ''} · ${when(item.published || item.added_at)}`),
  );
}

function renderReader() {
  const item = state.reader;
  const source = sourceOf(item);
  const bar = h('div', { class: 'toolbar reader-bar' },
    h('button', { onclick: () => show('feed'), title: 'Esc' }, '← Feed'),
    h('span', { class: 'grow' }),
    h('button', { onclick: () => setRead(item, !item.read_at), title: 'm' }, item.read_at ? 'Mark unread' : 'Mark read'),
    h('button', { onclick: () => openUrl(item.url), title: 'o' }, item.kind === 'video' ? 'Watch on YouTube' : 'Open original'),
  );
  if (item.kind === 'video') {
    main.replaceChildren(bar, videoReader(item, source));
    return;
  }
  const words = item.content ? item.content.replace(/<[^>]+>/g, ' ').split(/\s+/).filter(Boolean).length : 0;
  const meta = [source?.title, when(item.published || item.added_at, true), words ? `${Math.max(1, Math.round(words / 230))} min read` : null].filter(Boolean).join(' · ');
  const article = h('article', { class: 'reader' },
    h('h1', {}, item.title),
    h('p', { class: 'meta' }, meta),
    removedLine(item.removed));
  if (item.state === 'ready') {
    const content = h('div', { class: 'content' });
    content.innerHTML = item.content; // cleaned by clean.mjs; images are local copies
    content.addEventListener('click', (event) => {
      const link = event.target.closest('a[href]');
      if (!link) return;
      event.preventDefault();
      openUrl(link.href);
    });
    article.append(content);
  } else if (item.state === 'failed') {
    article.append(h('p', { class: 'notice bad' }, `This article could not be saved: ${item.error || 'unknown error'}.`));
  } else {
    article.append(h('p', { class: 'notice' }, 'This article is saved during the next sync (r).'));
  }
  main.replaceChildren(bar, article);
}

// A video: its summary, then its transcript.
function videoReader(item, source) {
  const transcript = item.transcript;
  const length = transcript ? transcript.paragraphs.at(-1)[0] : 0;
  const meta = [source?.title, when(item.published || item.added_at, true), length ? `${Math.max(1, Math.round(length / 60))} min video` : null];
  const article = h('article', { class: 'reader video' },
    h('h1', {}, item.title),
    h('p', { class: 'meta' }, meta.filter(Boolean).join(' · ')));
  if (!transcript) {
    article.append(h('p', { class: 'notice' }, item.transcript_error
      ? `No transcript: ${item.transcript_error}. Feed tries again during the next syncs, for two days.`
      : 'The transcript is fetched during the next sync (r).'));
    return article;
  }
  const about = (transcript.auto ? 'Auto-generated captions' : 'Captions') + (transcript.language ? `, ${transcript.language}` : '');
  article.append(
    summarySection(item),
    h('section', { class: 'transcript' },
      h('div', { class: 'section-head' }, h('h2', {}, 'Transcript'), h('span', { class: 'about' }, about)),
      h('div', { class: 'content' }, transcript.paragraphs.map(([start, text]) => h('p', {}, timeLink(item, start, clock(start)), ' ', text)))),
  );
  return article;
}

function summarySection(item) {
  const { claude, on, running, working } = state.summaries;
  const head = h('div', { class: 'section-head' }, h('h2', {}, 'Summary'),
    item.summary_template && item.summary ? h('span', { class: 'about' }, item.summary_template) : null);
  if (claude && state.templates.length) {
    const picked = state.pickedTemplate ?? state.summaries.template;
    head.append(
      h('span', { class: 'grow' }),
      h('select', { 'aria-label': 'Template', onchange: (e) => { state.pickedTemplate = Number(e.target.value); } },
        state.templates.map((t) => h('option', { value: String(t.id), selected: t.id === picked }, t.name))),
      h('button', { onclick: () => summarize(item), disabled: !canSummarize(item), title: 's' }, item.summary ? 'Summarize again' : 'Summarize'),
    );
  }
  const section = h('section', { class: 'summary' }, head);
  const waiting = item.summary_state === 'waiting';
  if (waiting && !claude) {
    section.append(h('p', { class: 'notice' }, NO_CLAUDE));
  } else if (waiting && working === item.id) {
    section.append(h('p', { class: 'notice' }, item.summary ? 'Claude is summarizing the video again…' : 'Claude is summarizing the video…'));
  } else if (waiting && item.summary_error) {
    section.append(h('p', { class: 'notice bad' }, `The last try failed: ${item.summary_error}. Feed tries again after the next sync.`));
  } else if (waiting) {
    section.append(h('p', { class: 'notice' }, running ? 'Claude summarizes the video after the ones before it.' : 'Claude summarizes the video after the next sync.'));
  } else if (item.summary_state === 'failed') {
    section.append(h('p', { class: 'notice bad' }, `The summary failed: ${item.summary_error || 'unknown error'}.`));
  } else if (!item.summary) {
    section.append(h('p', { class: 'notice' }, !claude ? NO_CLAUDE
      : !state.templates.length ? 'Add a template in Settings to summarize videos.'
      : on ? 'This video is not summarized by itself, as it is older or read. Summarize it with the template picked above.'
      : 'Summarize the video with the template picked above, or turn on summaries of new videos in Settings.'));
  }
  if (item.summary) {
    section.append(h('div', { class: 'content' }, markdownNodes(parseMarkdown(item.summary), item)));
  }
  return section;
}

const NO_CLAUDE = 'Summaries need Claude Code, which Feed did not find. Install it and log in by running claude once.';

// A summary's Markdown, built from text nodes (markdown.mjs).
function markdownNodes(blocks, item) {
  return blocks.map((block) => {
    if (block.type === 'h') return h('h3', {}, inlineNodes(block.inline, item));
    if (block.type === 'hr') return h('hr');
    if (block.type === 'ul' || block.type === 'ol') {
      return h(block.type, {}, block.items.map((li) => h('li', {}, inlineNodes(li.inline, item), markdownNodes(li.children, item))));
    }
    return h('p', {}, inlineNodes(block.inline, item));
  });
}

function inlineNodes(parts, item) {
  return parts.map((part) => part.type === 'text' ? part.text
    : part.type === 'strong' ? h('strong', {}, inlineNodes(part.children, item))
    : part.type === 'em' ? h('em', {}, inlineNodes(part.children, item))
    : part.type === 'code' ? h('code', {}, part.text)
    : timeLink(item, part.seconds, part.text));
}

// A moment in the video, which opens it there in YouTube.
function timeLink(item, seconds, text) {
  const url = atTime(item.url, seconds);
  return h('a', { href: url, class: 'time', title: `Watch from ${clock(seconds)}`, onclick: (e) => { e.preventDefault(); openUrl(url); } }, text);
}

const REMOVED_NAMES = {
  ads: ['ad', 'ads'],
  promos: ['promotion', 'promotions'],
  polls: ['poll', 'polls'],
  embeds: ['embed', 'embeds'],
  'header image': ['header image', 'header images'],
};

function removedLine(removed) {
  const parts = Object.entries(removed || {}).filter(([, n]) => n > 0)
    .map(([what, n]) => { const [one, many] = REMOVED_NAMES[what] || [what, what]; return n === 1 && what === 'header image' ? one : `${n} ${n === 1 ? one : many}`; });
  return parts.length ? h('p', { class: 'removed' }, `Removed: ${parts.join(', ')}`) : null;
}

function renderSettings() {
  const input = h('input', { type: 'text', name: 'url', placeholder: 'https://… a YouTube channel, a Substack or a site with an RSS feed', 'aria-label': 'Address', disabled: state.adding, autocomplete: 'off', spellcheck: 'false' });
  const form = h('form', { class: 'add', onsubmit: async (e) => {
    e.preventDefault();
    const value = input.value.trim();
    if (value && (await addSource(value))) input.value = '';
  } },
    input,
    h('button', { type: 'submit', disabled: state.adding }, state.adding ? 'Adding…' : 'Add'));

  const sources = state.sources.length
    ? h('ul', { class: 'sources' }, state.sources.map((s) => h('li', {},
        h('div', { class: 'grow' },
          h('div', { class: 'name' }, s.title),
          h('div', { class: s.error ? 'meta bad' : 'meta' },
            [s.kind === 'youtube' ? 'YouTube' : s.site, KIND_NAMES[s.kind],
              s.error ? `failed: ${s.error}` : s.synced_at ? `synced ${when(s.synced_at, true)}` : 'not synced yet'].join(' · '))),
        h('button', { onclick: () => removeSource(s) }, 'Remove'))))
    : h('p', { class: 'muted' }, 'No sources yet.');

  main.replaceChildren(h('div', { class: 'settings' },
    h('h2', {}, 'Sources'),
    sources,
    form,
    h('p', { class: 'muted small' }, 'A new source starts with its three newest items. Articles are saved with their images and read here, without ads; videos open here with their transcript and summary.'),
    h('h2', {}, 'Summaries'),
    summarySettings(),
    h('h2', { id: 'reader-style' }, 'Reader'),
    h('div', { class: 'choices reader-styles', role: 'radiogroup', 'aria-labelledby': 'reader-style' },
      READER_STYLES.map(([value, name, about]) => h('label', {},
        h('input', { type: 'radio', name: 'reader-style', value, checked: value === state.readerStyle, onchange: () => setReaderStyle(value) }),
        h('span', { class: `name ${value}` }, name),
        h('span', { class: 'meta' }, about)))),
    h('h2', {}, 'Data'),
    h('p', {}, 'Saved in ', h('code', {}, state.dataDir), `. Read items are deleted ${state.keepReadDays} days after they were marked read.`),
    h('h2', {}, 'Updates'),
    updates.channelSettings(),
    h('h2', {}, 'Keys'),
    h('table', { class: 'keys' }, KEYS.map(([key, what]) => h('tr', {}, h('td', {}, h('kbd', {}, key)), h('td', {}, what)))),
  ));
  if (!state.sources.length && !state.adding) input.focus();
}

// Settings > Summaries: summaries of new videos on or off, and the
// templates, the default one picked.
function summarySettings() {
  const { claude, on, error, model } = state.summaries;
  const templates = state.templates.length
    ? h('ul', { class: 'sources templates' }, state.templates.map((t) => h('li', {},
        h('label', { class: 'grow' },
          h('input', { type: 'radio', name: 'summary-template', checked: t.id === state.summaries.template, onchange: () => saveSettings({ summaryTemplate: t.id }) }),
          h('span', { class: 'name' }, t.name),
          h('span', { class: 'meta' }, t.prompt.split('\n')[0])),
        h('button', { onclick: () => editTemplate({ ...t }) }, 'Edit'),
        h('button', { onclick: () => removeTemplate(t) }, 'Remove'))))
    : h('p', { class: 'muted' }, 'No templates. Add one to summarize videos.');
  return h('div', {},
    h('label', { class: 'toggle' },
      h('input', { type: 'checkbox', checked: on, disabled: !claude && !on, onchange: (e) => saveSettings({ summaries: e.target.checked }) }),
      h('span', {}, 'Summarize new videos with Claude Code')),
    h('p', { class: 'muted small' }, claude
      ? `During a sync Feed fetches each new video's captions from YouTube. With this on, Claude (${model}) then summarizes the unread videos of the last week, through Claude Code on your Claude subscription: Feed sends it the transcript, the title and the channel, and the template. Any video can be summarized in the reader.`
      : NO_CLAUDE),
    error ? h('p', { class: 'small bad' }, `The last summary failed: ${error}`) : null,
    h('p', { class: 'small' }, 'Templates say what a summary is to say. New videos follow the one picked.'),
    templates,
    state.editing ? templateEditor() : h('button', { onclick: () => editTemplate({ id: null, name: '', prompt: '' }) }, 'New template'),
  );
}

function editTemplate(template) {
  state.editing = template;
  render();
  main.querySelector(template.id ? '.template-editor textarea' : '.template-editor input')?.focus();
}

function templateEditor() {
  const editing = state.editing;
  const name = h('input', { type: 'text', value: editing.name, placeholder: 'Name', 'aria-label': 'Name', maxlength: '100', autocomplete: 'off', oninput: (e) => { editing.name = e.target.value; } });
  const prompt = h('textarea', { rows: '9', 'aria-label': 'What the summary is to say', placeholder: 'What the summary is to say, for example: "List the key points with the time each starts. Write in English."', oninput: (e) => { editing.prompt = e.target.value; } }, editing.prompt);
  const form = h('form', { class: 'template-editor', onsubmit: (e) => { e.preventDefault(); saveTemplate(); } },
    name,
    prompt,
    h('div', { class: 'row' },
      h('button', { type: 'submit' }, editing.id ? 'Save' : 'Add'),
      h('button', { type: 'button', onclick: () => { state.editing = null; render(); } }, 'Cancel'),
      h('span', { class: 'muted small' }, 'Feed gives Claude the transcript with times; Claude answers in Markdown, with moments as [4:05].')));
  return form;
}

// The reader's styles, as server.py's READER_STYLES; style.css sets each.
const READER_STYLES = [
  ['editorial', 'Editorial serif', 'Source Serif text with Inter headings, as on Medium (default)'],
  ['modern', 'Modern sans', 'Inter throughout'],
  ['book', 'Book serif', 'Literata throughout, with small-caps section labels'],
  ['system', 'System sans', 'Noto Sans, the system font'],
];

const KIND_NAMES = { feed: 'RSS feed', youtube: 'channel feed', sitemap: 'site map (no feed)' };
const KEYS = [
  ['Ctrl+1 / Ctrl+2', 'Feed / Settings'],
  ['j / k', 'Next / previous item (also ↓ / ↑)'],
  ['Enter / o', 'Open the item: an article, or a video with its summary'],
  ['m', 'Mark read or unread'],
  ['u', 'Unread or all items'],
  ['r', 'Sync'],
  ['Esc', 'Back to the feed'],
  ['o (reader)', 'Open the original: an article in the browser, a video in YouTube'],
  ['s (reader)', 'Summarize the video (again) with the template picked'],
];

function when(seconds, long = false) {
  if (!seconds) return '';
  const date = new Date(seconds * 1000);
  const ago = (Date.now() - date) / 1000;
  if (ago >= 0 && ago < 3600) return `${Math.max(1, Math.round(ago / 60))} min${long ? ' ago' : ''}`;
  if (ago >= 0 && ago < 86400) return `${Math.round(ago / 3600)} h${long ? ' ago' : ''}`;
  if (ago >= 0 && ago < 7 * 86400) return `${Math.round(ago / 86400)} d${long ? ' ago' : ''}`;
  const sameYear = date.getFullYear() === new Date().getFullYear();
  return date.toLocaleDateString([], { day: 'numeric', month: 'short', year: sameYear ? undefined : 'numeric' });
}

let toastTimer;
function toast(text, ms = 2500) {
  const el = $('toast');
  el.textContent = text;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, ms);
}

function banner(text) {
  $('banner').textContent = text;
  $('banner').hidden = false;
}

// --- keys -----------------------------------------------------------------------------

addEventListener('keydown', (event) => {
  if (event.ctrlKey && !event.altKey && !event.metaKey && !event.shiftKey && (event.key === '1' || event.key === '2')) {
    event.preventDefault();
    show(event.key === '1' ? 'feed' : 'settings');
    return;
  }
  // Keys typed into a field stay there; a radio or checkbox (Settings) has no use for them.
  if (event.ctrlKey || event.altKey || event.metaKey || event.target.closest('input:not([type="radio"], [type="checkbox"]), select, textarea')) return;
  const key = event.key;
  if (key === 'r') return void sync();
  if (state.view === 'feed') {
    const items = visible();
    const item = items[state.selected];
    if (key === 'j' || key === 'ArrowDown') moveSelection(1, items.length);
    else if (key === 'k' || key === 'ArrowUp') moveSelection(-1, items.length);
    else if (key === 'Home') moveSelection(-Infinity, items.length);
    else if (key === 'End') moveSelection(Infinity, items.length);
    else if ((key === 'Enter' || key === 'o') && item) openItem(item);
    else if (key === 'm' && item) setRead(item, !item.read_at);
    else if (key === 'u') { state.show = state.show === 'unread' ? 'all' : 'unread'; render(); }
    else return;
    event.preventDefault();
  } else if (state.view === 'reader') {
    const item = state.reader;
    if (key === 'Escape') show('feed');
    else if (key === 'm') setRead(item, !item.read_at);
    else if (key === 'o') openUrl(item.url);
    else if (key === 's' && item.kind === 'video') summarize(item);
    else if (key === 'j') scrollBy({ top: 120 });
    else if (key === 'k') scrollBy({ top: -120 });
    else return;
    event.preventDefault();
  } else if (key === 'Escape') {
    show('feed');
  }
});

function moveSelection(step, length) {
  if (!length) return;
  state.selected = Math.max(0, Math.min(length - 1, state.selected + step));
  render();
}

$('sync').addEventListener('click', () => sync());

// --- start ----------------------------------------------------------------------------

updates = startUpdates($('update'), { busy: () => state.syncing || state.adding });

(async () => {
  try {
    await load();
  } catch (error) {
    main.replaceChildren(h('p', { class: 'pad bad' }, error.message));
    return;
  }
  render();
  sync();
})();
