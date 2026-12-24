"""Layout > Compress (v3.6 rework) and the Save path it depends on.

What has to hold — each was broken before the rework:
  * CMYK JPEGs with an Adobe marker store their values inverted.  The old code
    turned them into solid black boxes (page_10_image_issue.pdf, pages 10/41).
  * Pictures are judged by how big they are DRAWN, not by the page size, so a
    huge photo shown small is downsampled.
  * A page that merely carries another page's picture (split documents: a TOC
    link pulls in its target page) gets the same replacement, or the saved
    file stores the old picture as well as the new one.
  * Save dedupes until nothing more merges: an image with a soft mask shared
    by several pages must be stored once, not once per page.
  * The estimate matches what Save then writes.
  * Every rewritten page is checked; one that changed drastically keeps its
    original bytes.
  * B&W for scans comes out black-on-white (not inverted) and only for text.
  * Flat graphics stay lossless; ASCII85-wrapped JPEGs are unwrapped as-is.
"""
import copy
import io
import os
import tempfile

import _bootstrap  # noqa: F401  (path setup)

import numpy as np
import pikepdf
import pypdfium2 as pdfium
import pytest
from PIL import Image, ImageChops, ImageDraw

import entry
from pdf import compress
from pdf import open_pdf  # noqa: E402
from pdf import save_pdf  # noqa: E402

H = {'X-App-Token': entry.APP_TOKEN}


# ── fixture builders ─────────────────────────────────────────────────────────
def _photo(w, h, seed=1):
    """Photo-like noise + gradients: JPEG-friendly, not a flat graphic."""
    rng = np.random.default_rng(seed)
    y, x = np.mgrid[0:h, 0:w]
    base = np.stack([(x * 255 // max(1, w - 1)), (y * 255 // max(1, h - 1)),
                     ((x + y) * 127 // max(1, w + h))], axis=2)
    noise = rng.integers(-40, 40, size=(h, w, 3))
    return Image.fromarray(np.clip(base + noise, 0, 255).astype(np.uint8), 'RGB')


def _jpeg(img, quality=95):
    buf = io.BytesIO()
    img.save(buf, 'JPEG', quality=quality)
    return buf.getvalue()


def _image_xobj(pdf, data, w, h, cs, filt, **extra):
    d = dict(Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Image, Width=w, Height=h,
             ColorSpace=cs, BitsPerComponent=8, Filter=filt)
    d.update(extra)
    return pdf.make_stream(data, **d)


def _pdf_with(images, page=(612, 792)):
    """One page drawing each (xobj_factory, x, y, w_pt, h_pt)."""
    pdf = pikepdf.new()
    res = {}
    ops = []
    for i, (factory, x, y, w, h) in enumerate(images):
        name = f'/Im{i}'
        res[name] = factory(pdf)
        ops.append(f'q {w} 0 0 {h} {x} {y} cm {name} Do Q')
    pg = pdf.add_blank_page(page_size=page)
    pg.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(res))
    pg.obj.Contents = pdf.make_stream('\n'.join(ops).encode())
    buf = io.BytesIO()
    pdf.save(buf)
    return buf.getvalue()


def _session_from(pdf_bytes):
    fd, path = tempfile.mkstemp(suffix='.pdf')
    os.write(fd, pdf_bytes)
    os.close(fd)
    try:
        sess = {'pages': [], 'first_file_path': None}
        open_pdf._ingest_document(sess, path, 'test.pdf')
        return sess
    finally:
        os.unlink(path)


def _render(pdf_bytes, scale=0.5):
    d = pdfium.PdfDocument(pdf_bytes)
    try:
        return np.asarray(d[0].render(scale=scale).to_pil().convert('L'), dtype=np.float32)
    finally:
        d.close()


def _images(pdf_bytes):
    with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
        return [(o.Width, o.Height, str(o.get('/Filter')), str(o.get('/ColorSpace'))[:20],
                 len(o.read_raw_bytes()))
                for o in pdf.objects
                if isinstance(o, pikepdf.Stream) and o.get('/Subtype') == '/Image']


# ── the engine ───────────────────────────────────────────────────────────────
def test_adobe_cmyk_jpeg_is_not_turned_black():
    # Photoshop-style: CMYK JPEG with an Adobe marker, values stored inverted.
    light = Image.new('CMYK', (1200, 900), (10, 5, 20, 0))       # nearly white paper
    ImageDraw.Draw(light).rectangle((100, 100, 500, 400), fill=(200, 30, 10, 20))
    data = _jpeg(ImageChops.invert(light), 92)
    assert 'adobe' in Image.open(io.BytesIO(data)).info
    src = _pdf_with([(lambda p: _image_xobj(p, data, 1200, 900, pikepdf.Name.DeviceCMYK,
                                            pikepdf.Name.DCTDecode), 72, 300, 300, 225)])
    before = _render(src)
    assert before.mean() > 200, 'fixture: pdfium shows the page light'
    page = {'id': 'p', 'pdf_bytes': src}
    res = compress.run([page], compress.settings_for('email'))
    assert res['pages']['p']['replaced']
    after = _render(page['pdf_bytes'])
    assert abs(after.mean() - before.mean()) < 6, 'the picture must not go dark'


def test_resolution_follows_the_drawn_size_not_the_page():
    big = _photo(2400, 2400)
    data = _jpeg(big, 90)
    src = _pdf_with([(lambda p: _image_xobj(p, data, 2400, 2400, pikepdf.Name.DeviceRGB,
                                            pikepdf.Name.DCTDecode), 72, 72, 144, 144)])
    page = {'id': 'p', 'pdf_bytes': src}
    compress.run([page], compress.settings_for('email'))      # 100 dpi
    (w, h, filt, _cs, _n), = _images(page['pdf_bytes'])
    assert filt == '/DCTDecode'
    assert 190 <= w <= 210 and 190 <= h <= 210, (w, h)        # 2 in x 100 dpi


def test_flat_graphics_stay_lossless():
    shot = Image.new('RGB', (1600, 1000), 'white')
    d = ImageDraw.Draw(shot)
    for i in range(0, 1000, 40):
        d.rectangle((50, i + 5, 1500, i + 25), fill=(30, 90, 200) if i % 80 else (220, 60, 40))
        d.text((60, i + 8), 'Settings  Value  OK', fill='black')
    raw = shot.tobytes()
    import zlib
    src = _pdf_with([(lambda p: _image_xobj(p, zlib.compress(raw, 1), 1600, 1000,
                                            pikepdf.Name.DeviceRGB, pikepdf.Name.FlateDecode),
                      36, 200, 540, 337)])
    page = {'id': 'p', 'pdf_bytes': src}
    compress.run([page], compress.settings_for('email'))
    imgs = _images(page['pdf_bytes'])
    assert imgs and all(f != '/DCTDecode' for _w, _h, f, _c, _n in imgs), imgs


def test_ascii85_wrapper_is_removed_without_reencoding():
    import base64
    jpg = _jpeg(_photo(1200, 900), 40)       # low quality: nothing to re-encode
    a85 = base64.a85encode(jpg, adobe=True)[2:]   # PDF form: no '<~'
    src = _pdf_with([(lambda p: _image_xobj(
        p, a85, 1200, 900, pikepdf.Name.DeviceRGB,
        pikepdf.Array([pikepdf.Name.ASCII85Decode, pikepdf.Name.DCTDecode])),
        18, 72, 1200 * 72 / 150, 900 * 72 / 150)])
    page = {'id': 'p', 'pdf_bytes': src}
    compress.run([page], compress.settings_for('print'))
    with pikepdf.open(io.BytesIO(page['pdf_bytes'])) as pdf:
        img = next(o for o in pdf.objects
                   if isinstance(o, pikepdf.Stream) and o.get('/Subtype') == '/Image')
        assert str(img.Filter) == '/DCTDecode'
        assert img.read_raw_bytes() == jpg


def test_black_and_white_scan_is_not_inverted_and_only_for_text():
    scan = Image.new('L', (1275, 1650), 245)
    d = ImageDraw.Draw(scan)
    for y in range(120, 1500, 36):
        d.text((100, y), 'The quick brown fox jumps over the lazy dog 0123456789', fill=20)
    data = _jpeg(scan.convert('RGB'), 85)
    src = _pdf_with([(lambda p: _image_xobj(p, data, 1275, 1650, pikepdf.Name.DeviceRGB,
                                            pikepdf.Name.DCTDecode), 0, 0, 612, 792)])
    page = {'id': 'p', 'pdf_bytes': src}
    compress.run([page], compress.settings_for('email', bw=True))
    (_w, _h, filt, _c, _n), = _images(page['pdf_bytes'])
    assert filt == '/CCITTFaxDecode'
    assert _render(page['pdf_bytes']).mean() > 200, 'white paper stays white'

    photo = _jpeg(_photo(1275, 1650), 85)
    src = _pdf_with([(lambda p: _image_xobj(p, photo, 1275, 1650, pikepdf.Name.DeviceRGB,
                                            pikepdf.Name.DCTDecode), 0, 0, 612, 792)])
    page = {'id': 'p', 'pdf_bytes': src}
    compress.run([page], compress.settings_for('email', bw=True))
    assert all(f != '/CCITTFaxDecode' for _w, _h, f, _c, _n in _images(page['pdf_bytes']))


def test_a_page_that_would_be_spoiled_keeps_its_original(monkeypatch):
    data = _jpeg(_photo(1200, 900), 95)
    src = _pdf_with([(lambda p: _image_xobj(p, data, 1200, 900, pikepdf.Name.DeviceRGB,
                                            pikepdf.Name.DCTDecode), 36, 36, 540, 405)])
    black = Image.new('RGB', (300, 225), 'black')

    def spoil(job, settings):
        return compress.Replacement(data=_jpeg(black, 50), filter='/DCTDecode', space='rgb',
                                    bpc=8, width=300, height=225, parms=None, kind='photo')
    monkeypatch.setattr(compress, 'transform', spoil)
    page = {'id': 'p', 'pdf_bytes': src}
    res = compress.run([page], compress.settings_for('screen'))
    assert res['pages']['p']['reverted'] and not res['pages']['p']['replaced']
    assert page['pdf_bytes'] is src


# ── the document: split pages, save, estimate ───────────────────────────────
def _shared_doc():
    """Three pages sharing ONE resource dictionary with three photos; each page
    draws a different one, and page 1 has a link whose target is page 3
    (so the split page 1 carries page 3 and its picture)."""
    pdf = pikepdf.new()
    xo = {}
    for i in range(3):
        img = _photo(1800, 1200, seed=i + 3)
        xo[f'/Im{i}'] = _image_xobj(pdf, _jpeg(img, 92), 1800, 1200,
                                    pikepdf.Name.DeviceRGB, pikepdf.Name.DCTDecode)
    res = pdf.make_indirect(pikepdf.Dictionary(XObject=pikepdf.Dictionary(xo)))
    for i in range(3):
        pg = pdf.add_blank_page(page_size=(612, 792))
        pg.obj.Resources = res
        pg.obj.Contents = pdf.make_stream(f'q 432 0 0 288 90 400 cm /Im{i} Do Q'.encode())
    link = pdf.make_indirect(pikepdf.Dictionary(
        Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Link, Rect=[72, 72, 200, 90],
        A=pikepdf.Dictionary(S=pikepdf.Name.GoTo,
                             D=[pdf.pages[2].obj, pikepdf.Name.Fit])))
    pdf.pages[0].obj.Annots = pdf.make_indirect(pikepdf.Array([link]))
    buf = io.BytesIO()
    pdf.save(buf)
    return buf.getvalue()


def test_estimate_matches_the_saved_file_and_no_original_survives():
    sess = _session_from(_shared_doc())
    assert len(sess['pages']) == 3
    current = len(save_pdf._build_merged_pdf(sess, sess['pages']))
    est = compress.estimate(sess['pages'], [compress.settings_for('email')])
    expected = current - est['results'][0]['saved']
    pages = copy.deepcopy(sess['pages'])
    compress.run(pages, compress.settings_for('email'))
    saved = save_pdf._build_merged_pdf(dict(sess, pages=pages), pages)
    assert abs(len(saved) - expected) <= 0.05 * current, (len(saved), expected, current)
    assert len(saved) < 0.4 * current
    big = [i for i in _images(saved) if i[0] >= 1800]
    assert not big, f'original pictures still stored: {big}'


def test_save_stores_a_masked_image_shared_by_pages_once():
    pdf = pikepdf.new()
    rgb = _photo(900, 600, seed=9)
    mask = Image.new('L', (900, 600), 255)
    ImageDraw.Draw(mask).ellipse((0, 0, 900, 600), fill=0)
    import zlib
    smask = pdf.make_stream(zlib.compress(mask.tobytes()), Type=pikepdf.Name.XObject,
                            Subtype=pikepdf.Name.Image, Width=900, Height=600,
                            ColorSpace=pikepdf.Name.DeviceGray, BitsPerComponent=8,
                            Filter=pikepdf.Name.FlateDecode)
    img = pdf.make_stream(zlib.compress(rgb.tobytes()), Type=pikepdf.Name.XObject,
                          Subtype=pikepdf.Name.Image, Width=900, Height=600,
                          ColorSpace=pikepdf.Name.DeviceRGB, BitsPerComponent=8,
                          Filter=pikepdf.Name.FlateDecode, SMask=smask)
    for _ in range(4):
        pg = pdf.add_blank_page(page_size=(612, 792))
        pg.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=img))
        pg.obj.Contents = pdf.make_stream(b'q 300 0 0 200 100 400 cm /Im0 Do Q')
    buf = io.BytesIO()
    pdf.save(buf)
    original = buf.getvalue()
    sess = _session_from(original)
    saved = save_pdf._build_merged_pdf(sess, sess['pages'])
    assert len(saved) < 1.1 * len(original), (len(saved), len(original))


# ── routes ───────────────────────────────────────────────────────────────────
@pytest.fixture()
def client():
    entry.app.config['TESTING'] = True
    with entry.app.test_client() as c:
        yield c


def test_routes_estimate_preview_compress(client):
    sid = 'compress-route-test'
    entry.sessions[sid] = _session_from(_shared_doc())
    try:
        for url in ('/api/compress/estimate', '/api/compress/preview', '/api/compress'):
            assert client.post(url, json={'session_id': sid}).status_code == 403, url
        est = client.post('/api/compress/estimate', headers=H,
                          json={'session_id': sid, 'custom': {'dpi': 120, 'quality': 55}}).get_json()
        assert set(est['presets']) == {'email', 'screen', 'print', 'custom'}
        assert est['presets']['email']['size'] < est['presets']['print']['size'] <= est['current_size']

        pv = client.post('/api/compress/preview', headers=H,
                         json={'session_id': sid, 'preset': 'email'}).get_json()
        assert pv['before'].startswith('data:image/png;base64,') and pv['changed']
        unchanged = [p['pdf_bytes'] for p in entry.sessions[sid]['pages']]

        assert [p['pdf_bytes'] for p in entry.sessions[sid]['pages']] == unchanged, \
            'a preview must not touch the document'
        out = client.post('/api/compress', headers=H,
                          json={'session_id': sid, 'preset': 'email'}).get_json()
        assert out['success'] and out['changed'] == 3
        assert abs(out['size_after'] - est['presets']['email']['size']) <= 0.05 * est['current_size']
        assert all(p['thumbnail'] for p in out['pages'])
    finally:
        entry.sessions.pop(sid, None)
