/* Find and redact, copy pages, searchable, flatten, links, comments table
 * (viewer-document.js).  Run: node tests/js/viewer_document_tools.test.mjs */
import { loadViewer, makePages } from './viewer_harness.mjs';

const tests = [];
const test = (name, fn) => tests.push([name, fn]);
function eq(a, b, msg) {
  if (JSON.stringify(a) !== JSON.stringify(b))
    throw new Error(`${msg || 'not equal'}: expected ${JSON.stringify(b)}, got ${JSON.stringify(a)}`);
}

// answers: { url: body => reply }, ahead of the harness's own.
async function viewer(answers = {}) {
  const h = loadViewer({ sessA: { pages: makePages('sessA', 5, 'doc.pdf') },
                         sessB: { pages: makePages('sessB', 2, 'doc.pdf') } });
  const real = h.ctx.apiFetch;
  h.ctx.apiFetch = async (url, opts) => {
    const res = await real(url, opts);
    return answers[url] ? { ...res, json: async () => answers[url](JSON.parse(opts.body)) } : res;
  };
  h.toasts = [];
  h.ctx.showToast = (m) => h.toasts.push(m);
  h.asked = [];
  h.ctx.showConfirm = async (m) => { h.asked.push(m); return h.answer !== false; };
  h.run("openNewTab('sessA','')");
  await h.flush();
  await h.renderPages(0, 0);
  h.toasts.length = 0;
  return h;
}
const set = (h, id, v) => h.run(`document.getElementById('${id}').value = ${JSON.stringify(v)}`);
const MATCHES = '/api/viewer/redact_matches';

test('finding a word counts first and removes only after a yes', async () => {
  const h = await viewer({ [MATCHES]: b => b.count_only ? { success: true, count: 3, page_count: 2 }
    : { success: true, pages: [{ id: 'sessA-p1', thumbnail: 'x', count: 3 }], notes: 0, undo_count: 1, redo_count: 0 } });
  set(h, 'at-rx-find', ' 4711 ');
  h.answer = false;
  await h.run('redactFindAll()');
  eq(h.callsTo(MATCHES).map(c => [c.body.query, !!c.body.count_only]), [['4711', true]]);
  h.answer = true;
  await h.run('redactFindAll()'); await h.flush(20);
  eq(h.callsTo(MATCHES).map(c => !!c.body.count_only), [true, true, false]);
  eq(h.run('[pwIsDocDirty(), _vUndoCount]'), [true, 1]);
  h.dispose();
});

test('nothing found, or too short a word, removes nothing', async () => {
  const h = await viewer({ [MATCHES]: () => ({ success: true, count: 0, page_count: 0 }) });
  set(h, 'at-rx-find', 'x');
  await h.run('redactFindAll()');
  eq(h.callsTo(MATCHES).length, 0);
  set(h, 'at-rx-find', 'xyz');
  await h.run('redactFindAll()');
  eq([h.asked.length, h.toasts.pop()], [0, 'toast.rx_none']);
  h.dispose();
});

test('flatten asks, waits for typed values, and reports', async () => {
  const h = await viewer({ '/api/viewer/flatten': () => ({ success: true, undo_count: 1, redo_count: 0,
    pages: [{ id: 'sessA-p2', thumbnail: 'f' }] }) });
  h.run("globalThis.order = []; _flushFF = async () => { order.push('values'); }");
  await h.run('flattenDocument()'); await h.flush(20);
  eq([h.asked.length, h.run('order.length > 0'), h.callsTo('/api/viewer/flatten').length], [1, true, 1]);
  eq(h.run("allPages.find(p => p.id === 'sessA-p2').thumbnail"), 'f');
  eq(h.toasts.pop(), 'toast.flatten_done');
  h.dispose();
});

test('a document with no scans is left unchanged', async () => {
  const h = await viewer({ '/api/viewer/make_searchable': () => ({ success: true, pages: [] }) });
  await h.run('makeSearchable()');
  eq([h.toasts.pop(), h.run('pwIsDocDirty()')], ['toast.searchable_none', false]);
  h.dispose();
});

test('page ranges are written the way they are typed', async () => {
  const h = await viewer();
  eq(h.run('[_rangeText([0,1,2,4]), _rangeText([3]), _rangeText([])]'), ['1-3, 5', '4', '']);
  h.dispose();
});

test('extracting opens a new unsaved tab and refuses a bad range', async () => {
  const h = await viewer({ '/api/extract_pages': b => ({ success: true, session_id: 'sessB', count: b.page_ids.length }) });
  h.run("_ctxPageId = 'sessA-p2'; pgCtxExtract()");
  eq(h.run("document.getElementById('extract-range').value"), '2');
  set(h, 'extract-range', '4-9');
  await h.run('doExtract()');
  eq([h.toasts.pop(), h.callsTo('/api/extract_pages').length], ['toast.extract_bad_range', 0]);
  set(h, 'extract-range', '4, 1-2');
  await h.run('doExtract()'); await h.flush(20);
  eq(h.callsTo('/api/extract_pages')[0].body.page_ids, ['sessA-p1', 'sessA-p2', 'sessA-p4']);
  eq(h.run('[SESSION_ID, pwIsDocDirty()]'), ['sessB', true]);
  h.dispose();
});

test('a link: drag, fill in, send; a page link by its number', async () => {
  const h = await viewer({ '/api/viewer/set_link': () => ({ success: true, links: [], undo_count: 1, redo_count: 0 }) });
  h.run("selectAnnotTool('link'); _lkSelect({ page_id: 'sessA-p1', rect: { x1: 10, y1: 20, x2: 60, y2: 40 } })");
  set(h, 'at-lk-kind', 'url'); set(h, 'at-lk-url', 'example.com');
  await h.run('linkApply()');
  let b = h.callsTo('/api/viewer/set_link')[0].body;
  eq([b.url, b.rect, b.annot_idx], ['example.com', { x: 10, y: 20, x2: 60, y2: 40 }, undefined]);
  h.run("_lkSelect({ page_id: 'sessA-p1', link: { annot_idx: 4, url: 'https://a.org', x: 0, y: 0, w: 9, h: 9 } })");
  eq(h.run("document.getElementById('at-lk-url').value"), 'https://a.org');
  set(h, 'at-lk-kind', 'page'); set(h, 'at-lk-page', '9');
  await h.run('linkApply()');
  eq([h.toasts.pop(), h.callsTo('/api/viewer/set_link').length], ['toast.link_page_range', 1]);
  set(h, 'at-lk-page', '3');
  await h.run('linkApply()');
  b = h.callsTo('/api/viewer/set_link')[1].body;
  eq([b.annot_idx, b.expect, b.dest], [4, 'https://a.org', 'sessA-p3']);
  h.dispose();
});

test('a jump inside the document goes to its page', async () => {
  const h = await viewer({ '/api/viewer/links': () => ({ links_by_page: {},
    all_links: { 'sessA-p1': [{ annot_idx: 0, x: 10, y: 700, w: 50, h: 12, dest: 'sessA-p4' },
                              { annot_idx: 1, x: 10, y: 600, w: 50, h: 12, dest: 'gone' }] } }) });
  await h.flush(20);
  h.run('globalThis.went = []; goToPage = i => went.push(i)');
  const n = h.run("document.getElementById('link-ov-sessA-p1').children.length");
  eq(n, 1, 'a link to a page that is gone is not offered');
  h.run(`document.getElementById('link-ov-sessA-p1').children[0].dispatch('click',
    { clientX: 0, clientY: 0, preventDefault() {}, stopPropagation() {} })`);
  eq(h.run('went'), [3]);
  h.dispose();
});

test('the comments table has a row for every comment and reply shown', async () => {
  const h = await viewer();
  h.run(`allAnnotations = { 'sessA-p2': [
    { subtype: 'Text', text: 'Check', author: 'Ann', replies: [{ text: 'Done', author: 'Bo' }],
      status: { state: 'Accepted' } }] }`);
  const rows = h.run('_commentRows()');
  eq(rows.map(r => [r[0], r[2], r[4], r[5]]), [
    ['comments.col_page', 'comments.col_author', 'comments.col_status', 'comments.col_text'],
    ['2', 'Ann', 'comments.status_accepted', 'Check'], ['2', 'Bo', '', 'Done']]);
  h.dispose();
});

let failed = 0;
for (const [name, fn] of tests) {
  try { await fn(); console.log('ok   ' + name); }
  catch (e) { failed++; console.log('FAIL ' + name + '\n     ' + e.stack.split('\n').slice(0, 4).join('\n     ')); }
}
console.log(`${tests.length - failed}/${tests.length} passed`);
process.exit(failed ? 1 : 0);
