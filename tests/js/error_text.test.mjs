/* errText / apiErr / resErr: a failure in the user's language (v3.7).
 *
 * Run: node tests/js/error_text.test.mjs
 */
import fs from 'node:fs';
import { loadViewer } from './viewer_harness.mjs';

const de = JSON.parse(fs.readFileSync(new URL('../../locales/de.json', import.meta.url), 'utf8'));
const h = loadViewer({}, { shared: true, layout: true });
h.ctx.window.t = (k, p) => (de[k] == null ? k : de[k].replace(/\{(\w+)\}/g, (m, n) => (p && p[n] != null) ? String(p[n]) : m));
h.ctx.t = h.ctx.window.t;
const call = (fn, arg) => { h.ctx.__arg = arg; return h.run(`${fn}(__arg)`); };
let failed = 0;
function eq(a, b, name) {
  const ok = a === b; if (!ok) failed++;
  console.log((ok ? 'ok   ' : 'FAIL ') + name + (ok ? '' : `\n     expected ${b}\n     got ${a}`));
}
eq(call('errText', { error: 'Page not found', error_key: 'err.page_gone' }), de['err.page_gone'], 'a key is translated');
eq(call('errText', { error: 'x', error_key: 'err.unexpected', error_args: { detail: 'odd' } }),
   de['err.unexpected'].replace('{detail}', 'odd'), 'the detail is filled in');
eq(call('errText', { file: 'a.pdf', error: 'x', error_key: 'err.file_gone' }), 'a.pdf: ' + de['err.file_gone'], 'the file is named');
eq(call('errText', { error: 'New reason', error_key: 'err.not_in_locale' }), 'New reason', 'an unknown key falls back to the text');
eq(call('errText', null), de['err.unexpected_plain'], 'no answer body');
eq((await call('resErr', { json: () => Promise.reject(new Error('not json')) })).message, de['err.unexpected_plain'], 'a reply that is not JSON');
h.dispose();
if (failed) process.exit(1);
