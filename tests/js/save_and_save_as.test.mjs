/* Save and Save As (v3.7): Save asks the first time and then writes to that same
 * file; Save As, and a strict subset of pages from Layout, always ask.
 *
 * Run: node tests/js/save_and_save_as.test.mjs
 */
import { loadViewer, makePages } from './viewer_harness.mjs';

const tests = [];
const test  = (name, fn) => tests.push([name, fn]);
function eq(a, b, msg) { if (a !== b) throw new Error(`${msg}: expected ${b}, got ${a}`); }

/** The app with a server that remembers where each document was saved. */
async function app() {
  const h = loadViewer({ sessA: { pages: makePages('sessA', 3, 'alpha.pdf') } },
                       { shared: true, layout: true, native: true });
  const real = h.ctx.apiFetch;
  h.saved = {};
  h.ctx.apiFetch = async (url, opts) => {
    const res  = await real(url, opts);
    const body = opts && opts.body ? JSON.parse(opts.body) : {};
    if (url === '/api/save' && (!body.page_ids || body.page_ids.length === 3)) h.saved[body.session_id] = body.save_path;
    if (url === '/api/save_target') return { ...res, json: async () => ({ path: h.saved[body.session_id] || null }) };
    return res;
  };
  h.run("openNewTab('sessA','')");
  await h.flush();
  h.writes = () => h.calls.filter(c => c.url === '/api/save').map(c => c.body.save_path);
  return h;
}
const layoutPages = (h, ticked) => h.run(`sessionId = 'sessA';
  pages = [1,2,3].map(n => ({ id: 'sessA-p' + n, filename: 'alpha.pdf', page_num: n, total_pages: 3 }));
  selectedIds = new Set(pages.slice(0, ${ticked}).map(p => p.id));`);

test('Save asks once, then writes to the same file', async () => {
  const h = await app();
  await h.run('viewerSaveToFile()'); await h.flush();
  eq(h.bridge.savedPaths.length, 1, 'the first Save asks');
  await h.run('viewerSaveToFile()'); await h.flush();
  eq(h.bridge.savedPaths.length, 1, 'the second does not');
  eq(h.writes().length, 2, 'but both write');
  eq(h.writes()[1], h.writes()[0], 'to the same file');
  h.dispose();
});

test('Save As always asks', async () => {
  const h = await app();
  await h.run('viewerSaveToFile()'); await h.run('viewerSaveToFile(true)'); await h.flush();
  eq(h.bridge.savedPaths.length, 2, 'dialogs');
  h.dispose();
});

test('Layout saves the whole document to the known file, a selection asks', async () => {
  const h = await app();
  await h.run('viewerSaveToFile()'); await h.flush();
  layoutPages(h, 3);
  await h.run('saveDocument()'); await h.flush();
  eq(h.bridge.savedPaths.length, 1, 'whole document: no dialog');
  layoutPages(h, 1);
  await h.run('saveDocument()'); await h.flush();
  eq(h.bridge.savedPaths.length, 2, 'selected pages: asks');
  h.dispose();
});

test('Save with nothing open does not bring up a dialog', async () => {
  const h = loadViewer({}, { shared: true, layout: true, native: true });
  await h.run('viewerSaveToFile()');
  eq(h.bridge.savedPaths.length, 0, 'dialogs');
  h.dispose();
});

let failed = 0;
for (const [name, fn] of tests) {
  try { await fn(); console.log('ok   ' + name); }
  catch (e) { failed++; console.log('FAIL ' + name + '\n     ' + e.message); }
}
console.log(`\n${tests.length - failed}/${tests.length} passed`);
if (failed) process.exit(1);
