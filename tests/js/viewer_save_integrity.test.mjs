/* Regression tests (v3.7): Save and Print wait for typed form values, and an
 * undo step that spans several pages refreshes all of them.
 *
 * Run: node tests/js/viewer_save_integrity.test.mjs
 */
import { loadViewer, makePages } from './viewer_harness.mjs';

const tests = [];
const test  = (name, fn) => tests.push([name, fn]);
function assert(cond, msg) { if (!cond) throw new Error(msg || 'assertion failed'); }
function eq(a, b, msg) {
  if (a !== b) throw new Error(`${msg || 'not equal'}: expected ${JSON.stringify(b)}, got ${JSON.stringify(a)}`);
}

async function viewer(nPages) {
  const h = loadViewer({ sessA: { pages: makePages('sessA', nPages, 'doc.pdf') } });
  h.ctx.showToast = () => {};
  h.run("openNewTab('sessA','')");
  await h.flush();
  await h.renderPages(0, nPages - 1);
  return h;
}

// Records the order requests START and FINISH; fill_form takes a while.
function traced(h) {
  const log = [];
  const real = h.ctx.apiFetch;
  h.ctx.apiFetch = async (url, o) => {
    const name = url.split('/').pop();
    log.push('> ' + name);
    if (name === 'fill_form') await new Promise(r => setTimeout(r, 15));
    const res = await real(url, o);
    log.push('< ' + name);
    return res;
  };
  return log;
}

for (const [label, call, route] of [
  ['Print', '_sendToPrint(null)', 'pdf'],
  ['Save',  'viewerSaveToFile()', 'save_blob'],
]) {
  test(`${label} waits for a value typed a moment ago`, async () => {
    const h = await viewer(1);
    h.ctx.nativePickSavePath = async () => undefined;       // browser path
    const log = traced(h);
    h.run("_ffPending.f1 = 'typed';");
    await h.run(call); await h.flush();
    const done = log.indexOf('< fill_form'), sent = log.indexOf('> ' + route);
    assert(done >= 0, 'the typed value was never sent');
    assert(sent > done, `${label} started before the value arrived: ${log.join(' ')}`);
    h.dispose();
  });
}

test('a send already under way is waited for too', async () => {
  const h = await viewer(1);
  const log = traced(h);
  h.run("_ffPending.f1 = 'typed'; _flushFF();");            // the timer fired
  await h.run('_flushFF()');
  assert(log.includes('< fill_form'), 'resolved before the value reached the server');
  h.dispose();
});

test('undoing a document-wide step refreshes every page it restored', async () => {
  const h = await viewer(3);
  const real = h.ctx.apiFetch;
  h.ctx.apiFetch = (url, o) => url.startsWith('/api/viewer/undo')
    ? Promise.resolve({ ok: true, status: 200, headers: { get: () => 'application/json' },
        json: async () => ({ page_id: 'sessA-p1', annotations: [], editable: [],
          thumbnail: 'T1', width_pts: 612, height_pts: 792, undo_count: 0, redo_count: 1,
          also: ['sessA-p2', 'sessA-p3'].map((id, i) => ({ page_id: id, annotations: [],
            editable: [], thumbnail: 'T' + (i + 2), width_pts: 612, height_pts: 792 })) }) })
    : real(url, o);
  h.run('var _hits = []; const _inv = _invalidateViewerPage;' +
        '_invalidateViewerPage = (id) => { _hits.push(id); return _inv(id); };');
  await h.run('viewerUndo()'); await h.flush(20);
  eq(h.run('allPages.map(p => p.thumbnail).join()'), 'T1,T2,T3');
  eq(h.run('_hits.join()'), 'sessA-p1,sessA-p2,sessA-p3', 're-rendered pages');
  h.dispose();
});

test('a value typed just before a tab change goes to the document it was typed in', async () => {
  const h = loadViewer({ sessA: { pages: makePages('sessA', 1, 'a.pdf') },
                         sessB: { pages: makePages('sessB', 1, 'b.pdf') } });
  h.ctx.showToast = () => {};
  h.run("openNewTab('sessB','')"); await h.flush();
  h.run("openNewTab('sessA','')"); await h.flush();
  const sent = [];
  const real = h.ctx.apiFetch;
  h.ctx.apiFetch = (url, o) => {
    if (url.endsWith('/fill_form')) sent.push(JSON.parse(o.body));
    return real(url, o);
  };
  h.run("_onFFChange({ currentTarget: { dataset: { ffId: 'f1' }, type: 'text', value: 'typed' } });");
  await h.run('_switchTab(0)'); await h.flush(20);
  eq(JSON.stringify(sent), JSON.stringify([{ session_id: 'sessA', values: { f1: 'typed' } }]));
  eq(h.run("_tabs.find(t => t.session_id === 'sessA').dirty"), true, 'the left tab is unsaved');
  eq(h.run('pwIsDocDirty()'), false, 'the tab in view was not changed');
  h.dispose();
});

test('unlocking a file never adds it to the document already open', async () => {
  const h = await viewer(1);
  const real = h.ctx.apiFetch;
  let body = null;
  h.ctx.apiFetch = (url, o) => {
    if (!url.endsWith('/retry_encrypted')) return real(url, o);
    body = JSON.parse(o.body);
    return Promise.resolve({ ok: false, status: 400, headers: { get: () => 'application/json' },
                             json: async () => ({ error: 'Incorrect password' }) });
  };
  h.run("_showOpenPasswordDialog('b.pdf', 'ref1', false);" +
        "document.getElementById('pw-open-input').value = 'x';");
  await h.run('submitOpenPassword()');
  eq(JSON.stringify(body), JSON.stringify({ ref: 'ref1', password: 'x' }));
  eq(h.run('_openPasswordRef'), 'ref1', 'kept, so the password can be typed again');
  h.dispose();
});

test('file names cannot break out of an attribute', async () => {
  const h = await viewer(1);
  eq(h.run(`_escHtml('a" onmouseover="x')`), 'a&quot; onmouseover=&quot;x');
  h.dispose();
});

let failed = 0;
for (const [name, fn] of tests) {
  try { await fn(); console.log('ok   ' + name); }
  catch (e) { failed++; console.log('FAIL ' + name + '\n     ' + e.message); }
}
console.log(`${tests.length - failed}/${tests.length} passed`);
process.exit(failed ? 1 : 0);
