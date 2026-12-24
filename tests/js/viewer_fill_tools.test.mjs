/* Ticks, crosses, dates, signatures and measuring (viewer-fill.js).
 * Run: node tests/js/viewer_fill_tools.test.mjs */
import { loadViewer, makePages } from './viewer_harness.mjs';

const tests = [];
const test = (name, fn) => tests.push([name, fn]);
function eq(a, b, msg) {
  if (JSON.stringify(a) !== JSON.stringify(b))
    throw new Error(`${msg || 'not equal'}: expected ${JSON.stringify(b)}, got ${JSON.stringify(a)}`);
}
function near(a, b, msg) { if (Math.abs(a - b) > .02) throw new Error(`${msg || 'not near'}: ${a} vs ${b}`); }

async function viewer() {
  const h = loadViewer({ sessA: { pages: makePages('sessA', 1, 'doc.pdf') } });
  h.toasts = [];
  h.ctx.showToast = (m) => h.toasts.push(m);
  h.run("openNewTab('sessA','')");
  await h.flush();
  await h.renderPages(0, 0);
  return h;
}
const set = (h, id, v, prop = 'value') => h.run(`document.getElementById('${id}').${prop} = ${JSON.stringify(v)}`);
const added = (h) => h.callsTo('/api/viewer/add_annotation').map(c => c.body);
// A press at block px (x, y), with the armed tool.
const press = (h, x, y, detail = 1) => h.run(`(() => {
  const block = document.getElementById('page-block-sessA-p1'), r = block.getBoundingClientRect();
  const target = { closest: (s) => s === '.page-block' ? block : null };
  _annotMouseDown({ button: 0, target, detail: ${detail}, clientX: r.left + ${x}, clientY: r.top + ${y},
                    preventDefault() {}, stopPropagation() {} });
})()`);
const scale = (h) => h.run("_pageBlocks.get('sessA-p1').renderScale * zoomLevel");

test('the number is worded as the server words it', async () => {
  const h = await viewer();                       // same cases as tests/test_measure.py
  for (const [pts, closed, ratio, unit, want] of [
    [[[0, 0], [72, 0]], false, 1, 'in', '1.00 in'],
    [[[0, 0], [72, 0]], false, 50, 'm', '1.27 m'],
    [[[0, 0], [30, 40]], false, 1, 'mm', '17.64 mm'],
    [[[0, 0], [72, 0], [72, 144], [0, 144]], true, 1, 'in', '2.00 in²'],
    [[[0, 0], [0, 144], [72, 144], [72, 0]], true, 12, 'ft', '2.00 ft²']])
    eq(h.run(`_measureLabel(${JSON.stringify(pts)}, ${closed}, ${ratio}, '${unit}')`), want);
  h.dispose();
});

test('a tick lands centred on the click and is not a comment', async () => {
  const h = await viewer();
  set(h, 'at-mark-size', '20'); set(h, 'at-mark-color', '#0000ff');
  h.run("selectAnnotTool('tick')");
  press(h, 150, 150);
  await h.flush(20);
  const [b] = added(h), sc = scale(h);
  eq([b.subtype, b.fill_mark, b.ink.length, b.border_color, b.border_width], ['Ink', 'Tick', 1, [0, 0, 1], 2.4]);
  const xs = b.ink[0].filter((_, i) => !(i % 2));
  near((Math.min(...xs) + Math.max(...xs)) / 2, 150 / sc);
  near(Math.max(...xs) - Math.min(...xs), 20);
  eq(h.run('_activeAnnotTool'), 'tick', 'ready for the next box');
  h.dispose();
});

test('a lifted tick keeps its size through a colour change, and can be resized', async () => {
  const h = await viewer();
  h.run(`_buildLiftedDraft({ tool: 'tick', annot_idx: 0, rect: [90, 90, 125, 125], border_width: 2.4,
    border_color: [0, 0, 0], strokes: [[100, 109, 107, 101.6, 120, 119]] }, 'sessA-p1')`);
  eq(h.run("document.getElementById('at-mark-size').value"), 20);
  set(h, 'at-mark-color', '#ff0000');
  h.run('_draft.style = _toolStyle()');
  eq(h.run('[_draft.style.lineWidth, _draft.style.lineColor]'), [2.4, [1, 0, 0]]);
  set(h, 'at-mark-size', '40');
  h.run('_markSizeChanged(); commitDraft()');
  await h.flush(20);
  const [b] = added(h), xs = b.ink[0].filter((_, i) => !(i % 2));
  eq(b.fill_mark, 'Tick');
  near(Math.max(...xs) - Math.min(...xs), 40);
  near((Math.max(...xs) + Math.min(...xs)) / 2, 110);
  h.dispose();
});

test('a date is one line of plain text on the page', async () => {
  const h = await viewer();
  set(h, 'at-date-text', '24.12.2026');
  h.run("selectAnnotTool('date')");
  press(h, 100, 200);
  await h.flush(20);
  const [b] = added(h);
  eq([b.subtype, b.fill_mark, b.text, b.border_width, b.is_comment],
     ['FreeText', 'Date', '24.12.2026', 0, false]);
  h.dispose();
});

test('a line can be told its real length, which sets the scale', async () => {
  const h = await viewer();
  set(h, 'at-ms-mode', 'distance'); set(h, 'at-ms-ratio', '1'); set(h, 'at-ms-unit', 'm');
  h.run("selectAnnotTool('measure')");
  h.run(`(() => {
    const st = _pageBlocks.get('sessA-p1'), sc = st.renderScale * zoomLevel;
    _draft = _makeDraftFrom({ tool: 'measure', page_id: 'sessA-p1', st, block: st.block, isLine: true });
    Object.assign(_draft, { x1: 10, y1: 10, x2: 10 + 144 * sc, y2: 10 });
  })()`);
  set(h, 'at-ms-real', '5.08');
  h.run('measureSetReal()');
  eq(h.run("+document.getElementById('at-ms-ratio').value"), 100);
  h.run('commitDraft()');
  await h.flush(20);
  const [b] = added(h);
  eq([b.subtype, b.measure, b.line_ends], ['Line', { ratio: 100, unit: 'm' }, ['slash', 'slash']]);
  h.dispose();
});

test('an area is built by clicking its corners, whatever Close shape says', async () => {
  const h = await viewer();
  set(h, 'at-poly-closed', false, 'checked');
  set(h, 'at-ms-mode', 'area'); set(h, 'at-ms-ratio', '10'); set(h, 'at-ms-unit', 'cm');
  h.run("selectAnnotTool('measure')");
  press(h, 50, 50); press(h, 150, 50); press(h, 150, 150);
  press(h, 150, 150, 2);
  await h.flush(20);
  const [b] = added(h);
  eq([b.subtype, b.vertices.length, b.measure], ['Polygon', 6, { ratio: 10, unit: 'cm' }]);
  h.dispose();
});

test('a copied measurement or tick is still one', async () => {
  const h = await viewer();
  const m = h.run(`_annotInfoToAddBody({ tool: 'measure', line: [0, 0, 10, 0], line_ends: ['slash', 'slash'],
    measure: { ratio: 5, unit: 'm' }, border_color: [1, 0, 0] })`);
  eq([m.subtype, m.measure], ['Line', { ratio: 5, unit: 'm' }]);
  const t = h.run("_annotInfoToAddBody({ tool: 'cross', strokes: [[0, 0, 5, 5]], border_color: [0, 0, 0] })");
  eq([t.subtype, t.fill_mark], ['Ink', 'Cross']);
  h.dispose();
});

test('white paper goes clear and the ink is kept', async () => {
  const h = await viewer();
  const out = h.run(`(() => {
    const px = new Uint8ClampedArray(4 * 9).fill(255);            // 3 x 3, white
    px.set([20, 20, 90, 255], 4 * 4);                             // ink in the middle
    const box = _clearPaper(px, 3, 3);
    return [box, px[3], px[4 * 4 + 3], px[4 * 4 + 2]];
  })()`);
  eq([...out[0]], [1, 1, 2, 2]);
  eq([out[1], out[2], out[3]], [0, 255, 90]);
  h.dispose();
});

test('drawing nothing says so; a drawn signature is placed as a picture', async () => {
  const h = await viewer();
  set(h, 'at-sig-mode', 'draw');
  h.run("selectAnnotTool('signature')");
  h.toasts.length = 0;
  press(h, 100, 100);
  await h.flush(20);
  eq([h.toasts[0], added(h).length], ['toast.sig_draw_first', 0]);
  h.run("_sigStrokes = [[[10, 20], [30, 5], [60, 25]]]");
  h.run("_sigDrawnPng = () => ({ dataUrl: 'data:image/png;base64,AA', w: 200, h: 100 })");
  set(h, 'at-sig-size', '20');
  press(h, 100, 100);
  await h.flush(20);
  const [b] = added(h);
  eq([b.subtype, b.image], ['Stamp', 'data:image/png;base64,AA']);
  near(b.rect[3] - b.rect[1], 28); near(b.rect[2] - b.rect[0], 56);
  h.dispose();
});

let failed = 0;
for (const [name, fn] of tests) {
  try { await fn(); console.log('ok   ' + name); }
  catch (e) { failed++; console.log('FAIL ' + name + '\n     ' + e.stack.split('\n').slice(0, 4).join('\n     ')); }
}
console.log(`${tests.length - failed}/${tests.length} passed`);
process.exit(failed ? 1 : 0);
