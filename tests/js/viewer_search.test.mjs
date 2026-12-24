/* Search box: only the newest search may show its results (v3.7).
 *
 * Run: node tests/js/viewer_search.test.mjs
 */
import { loadViewer } from './viewer_harness.mjs';

let failed = 0;
function eq(a, b, name) {
  const ok = JSON.stringify(a) === JSON.stringify(b); if (!ok) failed++;
  console.log((ok ? 'ok   ' : 'FAIL ') + name + (ok ? '' : `\n     expected ${JSON.stringify(b)}\n     got ${JSON.stringify(a)}`));
}
const h = loadViewer({}, {});
const waiting = {};
h.ctx.apiFetch = (url, o) => new Promise(resolve => {
  const body = JSON.parse(o.body);
  waiting[body.query || url] = data => resolve({ ok: true, status: 200, json: async () => data });
});
h.run(`SESSION_ID = 's1'`);
const type = q => { h.ctx.__q = q; h.run(`document.getElementById('search-input').value = __q; runSearch()`); };
const found = id => ({ matches: [{ page_idx: 0, page_id: id, rects: [{ x: 1, y: 1, w: 1, h: 1 }] }] });
const shown = () => h.run(`searchMatches.map(m => m.page_id)`);

type('val'); type('valve');
waiting.valve(found('new')); await h.flush();
eq(shown(), ['new'], 'the newest results are shown');
waiting.val(found('old')); await h.flush();
eq(shown(), ['new'], 'a slower, older search does not replace them');

type('pump');
waiting.pump({ matches: [], superseded: true }); await h.flush();
eq(shown(), ['new'], 'a search the server gave up on changes nothing');

type('gasket');
h.run(`SESSION_ID = 's2'`);
waiting.gasket(found('other-document')); await h.flush();
eq(shown(), ['new'], 'results do not follow the user into another document');

// Enter straight after typing searches for the new words at once; Enter again steps.
const enter = () => h.run(`onSearchKey({ key: 'Enter', preventDefault() {}, target: document.getElementById('search-input') })`);
h.run(`document.getElementById('search-input').value = 'motor'`);
enter();
eq(h.run(`searchCursor`), 0, 'Enter does not step through the previous results');
eq(!!waiting.motor, true, 'Enter searches for the new words at once');
waiting.motor({ matches: [{ page_idx: 0, page_id: 'm', rects: [{ x: 1, y: 1, w: 1, h: 1 }, { x: 2, y: 2, w: 1, h: 1 }] }] });
await h.flush(); enter(); await h.flush();
eq(h.run(`searchCursor`), 1, 'Enter again goes to the next match');

h.run(`prepareSearch()`);
eq(!!waiting['/api/viewer/prepare_search'], true, 'clicking into the box starts reading the pages');
h.dispose();
if (failed) process.exit(1);
