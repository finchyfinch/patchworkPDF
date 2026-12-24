/* The tools panel in 3.7: text-mark tools, form-field settings, single keys.
 * Run: node tests/js/viewer_tools_v37.test.mjs */
import { loadViewer, makePages } from './viewer_harness.mjs';

const tests = [];
const test = (name, fn) => tests.push([name, fn]);
function assert(cond, msg) { if (!cond) throw new Error(msg || 'assertion failed'); }
function eq(a, b, msg) {
  if (JSON.stringify(a) !== JSON.stringify(b))
    throw new Error(`${msg || 'not equal'}: expected ${JSON.stringify(b)}, got ${JSON.stringify(a)}`);
}

async function viewer() {
  const h = loadViewer({ sessA: { pages: makePages('sessA', 1, 'doc.pdf') } });
  h.ctx.showToast = () => {};
  h.run("openNewTab('sessA','')");
  await h.flush();
  await h.renderPages(0, 0);
  return h;
}

function drag(h, tool, x1, y1, x2, y2) {
  h.run(`(() => {
    selectAnnotTool('${tool}');
    const block = document.getElementById('page-block-sessA-p1');
    const r = block.getBoundingClientRect();
    _pageToolDragStart('${tool}', 'sessA-p1', _pageBlocks.get('sessA-p1'), block, r, ${x1}, ${y1});
    _pageToolDrag.curX = ${x2}; _pageToolDrag.curY = ${y2};
    _pageToolDragEnd({ clientX: r.left + ${x2}, clientY: r.top + ${y2} });
  })()`);
}
const set = (h, id, prop, v) => h.run(`document.getElementById('${id}').${prop} = ${JSON.stringify(v)}`);
const get = (h, id, prop) => h.run(`document.getElementById('${id}').${prop}`);

test('a thin drag with Underline marks the words it crosses, in its own colour', async () => {
  const h = await viewer();
  h.run(`_pageTextPageId = 'sessA-p1';
    _pageTextCache = [...'abc'].map((c, i) => ({ c, x: 50 + i * 8, y: 700, w: 7, h: 10 }))`);
  h.run("_markColour.underline = '#00ff00'");
  // straight along the line: no height at all
  h.run(`_tmMarkWords('Underline', 'sessA-p1', { x1: 45, x2: 80, y1: 704, y2: 704.5 })`);
  await h.flush(20);
  const b = h.callsTo('/api/viewer/add_annotation')[0].body;
  eq([b.subtype, b.text, b.quads.length, b.border_color], ['Underline', 'abc', 1, [0, 1, 0]]);
  h.dispose();
});

test('a thin drag counts for a mark tool, and still not for a redaction', async () => {
  const h = await viewer();
  h.run("globalThis.marked = 0; _PAGE_TOOL_DRAG.underline.commit = () => { marked++; }");
  drag(h, 'underline', 40, 60, 200, 61);
  eq(h.run('marked'), 1);
  drag(h, 'redact', 40, 60, 200, 61);
  await h.flush(20);
  eq(h.callsTo('/api/viewer/redact').length, 0);
  h.dispose();
});

test('each marking tool keeps the colour it was given', async () => {
  const h = await viewer();
  h.run("selectAnnotTool('highlight')");
  eq(get(h, 'at-hl-color', 'value'), '#ffeb00', 'a highlight starts yellow');
  h.run("selectAnnotTool('strikeout')");
  eq(get(h, 'at-hl-color', 'value'), '#db1a1a');
  h.dispose();
});

test('a dropdown is placed with its name and choices', async () => {
  const h = await viewer();
  h.run("selectAnnotTool('formfield')");
  set(h, 'at-ff-type', 'value', 'dropdown');
  set(h, 'at-ff-name', 'value', ' Size ');
  set(h, 'at-ff-options', 'value', 'Small\n\n Large \n');
  set(h, 'at-ff-required', 'checked', true);
  h.run("_PAGE_TOOL_DRAG.formfield.commit('sessA-p1', {x1:10,y1:10,x2:90,y2:30})");
  await h.flush(20);
  const f = h.callsTo('/api/viewer/add_form_field')[0].body.field;
  eq([f.type, f.name, f.options, f.required], ['dropdown', 'Size', ['Small', 'Large'], true]);
  h.dispose();
});

test('with a field selected the panel shows it and changes only what differs', async () => {
  const h = await viewer();
  h.run(`_allFormFields = {'sessA-p1': [{ id: 'f1', type: 'dropdown', name: 'Size',
    options: ['A'], required: false, x1: 1, y1: 1, x2: 9, y2: 9, page_h: 792 }]}`);
  h.run("selectAnnotTool('formfield'); _ffSelect('sessA-p1', 'f1')");
  eq([get(h, 'at-ff-name', 'value'), get(h, 'at-ff-options', 'value')], ['Size', 'A']);
  set(h, 'at-ff-options', 'value', 'A\nB');
  h.run('ffPanelChanged()');
  await h.flush(20);
  eq(h.callsTo('/api/viewer/update_form_field')[0].body.updates, { options: ['A', 'B'] });
  // another type means another field
  h.run("_allFormFields = {'sessA-p1': [{ id: 'f1', type: 'dropdown', name: 'Size' }]}");
  set(h, 'at-ff-type', 'value', 'text');
  h.run('ffTypeChanged()');
  eq(h.run('_ffSel'), null);
  h.run('ffPanelChanged()');
  await h.flush(20);
  eq(h.callsTo('/api/viewer/update_form_field').length, 1);
  h.dispose();
});

test('choosing one radio button lets go of the others in its group', async () => {
  const h = await viewer();
  h.run(`_allFormFields = {'sessA-p1': [
    { id: 'a', type: 'radio', name: 'C', value: 'on' }, { id: 'b', type: 'radio', name: 'C', value: 'off' },
    { id: 'c', type: 'radio', name: 'Other', value: 'on' }]}`);
  h.run("_onFFChange({ currentTarget: { dataset: { ffId: 'b' }, type: 'radio', checked: true, value: 'on' } })");
  eq(h.run("_allFormFields['sessA-p1'].map(f => f.value)"), ['off', 'on', 'on']);
  h.dispose();
});

test('Crop asks to remove only when the box is ticked', async () => {
  const h = await viewer();
  drag(h, 'crop', 20, 20, 200, 200);
  await h.flush(20);
  set(h, 'at-crop-remove', 'checked', true);
  drag(h, 'crop', 20, 20, 200, 200);
  await h.flush(20);
  eq(h.callsTo('/api/viewer/crop').map(c => c.body.remove), [false, true]);
  h.dispose();
});

test('the Hand button in the zoom bar turns on and off', async () => {
  const h = await viewer();
  h.run('toggleHandTool()');
  eq(h.run('viewerTool'), 'hand');
  h.run('toggleHandTool()');
  eq(h.run('viewerTool'), 'pointer');
  h.dispose();
});

let failed = 0;
for (const [name, fn] of tests) {
  try { await fn(); console.log(`PASS  ${name}`); }
  catch (e) { failed++; console.log(`FAIL  ${name}\n      ${e.message}`); }
}
console.log(`\n${tests.length - failed}/${tests.length} passed`);
process.exit(failed ? 1 : 0);
