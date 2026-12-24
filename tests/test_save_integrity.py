"""What the user opened, typed and protected must still be there after Save/Print.

Five field-reproducible losses fixed in v3.7, none of which any test caught:

  * a protected file opened by double-click was saved back UNPROTECTED, and a
    failed encryption was reported as a normal save;
  * Save emptied the target before writing it, so a full disk destroyed it;
  * internal links (table of contents, index) were dead after Save;
  * Print left out filled form values;
  * Layout's header/footer garbled accented letters, landed sideways on rotated
    pages, could not be undone, and could blank a page it could not decode.
"""
import io
import os

import _bootstrap  # noqa: F401  (path setup)

import pikepdf
import pypdf
import pytest

import entry
from bootstrap import recovery
from pdf import pdf_core
from pdf import open_pdf  # noqa: E402
from pdf import save_pdf  # noqa: E402

W, H = 400.0, 600.0


@pytest.fixture()
def post():
    entry.app.config['TESTING'] = True
    with entry.app.test_client() as c:
        yield lambda url, body: c.post(url, json=body,
                                       headers={'X-App-Token': entry.APP_TOKEN})


@pytest.fixture(autouse=True)
def _clean_sessions():
    before = set(entry.sessions)
    yield
    for sid in set(entry.sessions) - before:
        recovery.clear(entry.sessions.pop(sid))


def _bytes(pdf):
    buf = io.BytesIO()
    pdf.save(buf)
    return buf.getvalue()


def _link(pdf, **target):
    return pdf.make_indirect(pikepdf.Dictionary(
        Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Link,
        Rect=[10, 10, 100, 30], **target))


def _linked_doc():
    """Page 1 links to pages 2, 3 and 4 in the three ways a PDF can say it."""
    pdf = pikepdf.new()
    for i in range(4):
        page = pdf.add_blank_page(page_size=(W, H))
        page.Contents = pdf.make_stream(b'% page ' + str(i + 1).encode())
    p = pdf.pages
    named = pikepdf.Array([p[2].obj, pikepdf.Name.XYZ, 0, 321, None])
    pdf.Root.Names = pikepdf.Dictionary(Dests=pikepdf.Dictionary(
        Names=[pikepdf.String('chapter-3'), pikepdf.Dictionary(D=named)]))
    p[0].Annots = pikepdf.Array([
        _link(pdf, Dest=pikepdf.Array([p[1].obj, pikepdf.Name.Fit])),
        _link(pdf, Dest=pikepdf.String('chapter-3')),
        _link(pdf, A=pikepdf.Dictionary(S=pikepdf.Name.GoTo, D=pikepdf.Array(
            [p[3].obj, pikepdf.Name.FitH, 200]))),
        _link(pdf, A=pikepdf.Dictionary(S=pikepdf.Name.URI,
                                        URI=pikepdf.String('https://example.com/'))),
    ])
    return _bytes(pdf)


def _open(post, tmp_path, data, name='doc.pdf'):
    path = tmp_path / name
    path.write_bytes(data)
    body = post('/api/open_paths', {'paths': [str(path)]}).get_json()
    assert not body['errors'], body['errors']
    return body['session_id'], [p['id'] for p in body['pages']]


def _save(post, sid, path, **extra):
    r = post('/api/save', {'session_id': sid, 'save_path': str(path), **extra})
    assert r.get_json()['success']
    return path.read_bytes()


def _jumps(data, page=0):
    """[(marker comment of the page each internal link lands on, fit args)]"""
    out = []
    with pikepdf.open(io.BytesIO(data)) as pdf:
        pages = {p.obj.objgen: p for p in pdf.pages}
        for a in pdf.pages[page].get('/Annots', []):
            if '/A' in a and a.A.S == '/GoTo':
                d = list(a.A.D)
                target = pages[d[0].objgen]        # KeyError = a dead link
                target.contents_coalesce()
                body = target.Contents.read_bytes()
                out.append((int(body.split(b'% page ')[1][:1]),
                            [str(d[1])] + [float(v) for v in d[2:] if v is not None]))
        assert b'PWDest' not in b''.join(
            repr(o).encode() for o in pdf.objects if isinstance(o, pikepdf.Dictionary))
    return out


ALL = [(2, ['/Fit']), (3, ['/XYZ', 0.0, 321.0]), (4, ['/FitH', 200.0])]


# ── internal links ──────────────────────────────────────────────────────────

def test_every_kind_of_internal_link_survives_save(post, tmp_path):
    sid, _ = _open(post, tmp_path, _linked_doc())
    data = _save(post, sid, tmp_path / 'out.pdf')
    assert _jumps(data) == ALL
    with pikepdf.open(io.BytesIO(data)) as pdf:         # web links untouched
        assert str(pdf.pages[0].Annots[3].A.URI) == 'https://example.com/'


def test_links_follow_their_page_when_pages_move(post, tmp_path):
    sid, ids = _open(post, tmp_path, _linked_doc())
    post('/api/reorder', {'session_id': sid, 'order': [ids[0], ids[3], ids[2], ids[1]]})
    post('/api/rotate', {'session_id': sid, 'page_id': ids[0], 'direction': 90})
    assert [p['id'] for p in entry.sessions[sid]['pages']] == [ids[0], ids[3], ids[2], ids[1]]
    assert _jumps(_save(post, sid, tmp_path / 'out.pdf')) == ALL


def test_a_link_to_a_page_that_is_gone_is_removed(post, tmp_path):
    sid, ids = _open(post, tmp_path, _linked_doc())
    post('/api/delete', {'session_id': sid, 'page_id': ids[2]})
    data = _save(post, sid, tmp_path / 'out.pdf')
    assert _jumps(data) == [ALL[0], ALL[2]]
    data = _save(post, sid, tmp_path / 'part.pdf', page_ids=[ids[0], ids[3]])
    assert _jumps(data) == [ALL[2]]


def test_links_survive_open_save_open_save(post, tmp_path):
    sid, _ = _open(post, tmp_path, _linked_doc())
    once = _save(post, sid, tmp_path / 'one.pdf')
    sid, _ = _open(post, tmp_path, once, 'one.pdf')
    assert _jumps(_save(post, sid, tmp_path / 'two.pdf')) == ALL


def test_links_survive_in_a_protected_document(post, tmp_path):
    path = tmp_path / 'p.pdf'
    with pikepdf.open(io.BytesIO(_linked_doc())) as pdf:    # another program's file
        pdf.save(path, encryption=pikepdf.Encryption(user='pw', owner='boss'))
    entry.sessions['si-link'] = {'pages': [], 'first_file_path': str(path)}
    open_pdf._preload_file(str(path), 'si-link', password='pw')
    out = _save(post, 'si-link', tmp_path / 'out.pdf')
    with pikepdf.open(io.BytesIO(out), password='pw') as pdf:
        assert _jumps(_bytes_plain(pdf)) == ALL


def test_links_survive_through_the_password_dialog(post, tmp_path):
    path = tmp_path / 'p.pdf'
    with pikepdf.open(io.BytesIO(_linked_doc())) as pdf:
        pdf.save(path, encryption=pikepdf.Encryption(user='pw', owner='boss'))
    asked = post('/api/open_paths', {'paths': [str(path)]}).get_json()
    ref = asked['password_required'][0]['ref']
    sid = post('/api/retry_encrypted', {'session_id': asked['session_id'], 'ref': ref,
                                        'password': 'pw'}).get_json()['session_id']
    out = _save(post, sid, tmp_path / 'out.pdf')
    with pikepdf.open(io.BytesIO(out), password='pw') as pdf:
        assert _jumps(_bytes_plain(pdf)) == ALL


def _bytes_plain(pdf):
    buf = io.BytesIO()
    pdf.save(buf, encryption=False)
    return buf.getvalue()


# ── passwords ───────────────────────────────────────────────────────────────

def _encrypted(user, owner):
    w = pypdf.PdfWriter()
    w.add_blank_page(W, H)
    w.encrypt(user_password=user, owner_password=owner, algorithm='AES-256')
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


@pytest.mark.parametrize('user,owner,typed,keeps', [
    ('same', 'same', 'same', True),       # every file this app protects
    ('user', 'owner', 'owner', True),
    ('user', 'owner', 'user', True),
    ('', 'owner', 'owner', False),        # opens freely; owner only lifts limits
    ('', 'owner', '', False),
])
def test_an_open_password_is_recognised(user, owner, typed, keeps):
    reader = pypdf.PdfReader(io.BytesIO(_encrypted(user, owner)))
    opened, _restricted, is_open = open_pdf._open_encrypted_reader(reader, typed)
    assert opened and is_open is keeps


def test_a_double_clicked_protected_file_stays_protected(post, tmp_path):
    path = tmp_path / 'secret.pdf'
    path.write_bytes(save_pdf._encrypt_pdf_bytes(_linked_doc(), 'pw'))
    sid = 'si-protected'
    entry.sessions[sid] = {'pages': [], 'first_file_path': str(path)}
    open_pdf._preload_file(str(path), sid)
    assert entry.sessions[sid]['needs_password']
    assert post('/api/unlock_session', {'session_id': sid, 'password': 'pw'}).status_code == 200

    page_id = entry.sessions[sid]['pages'][0]['id']
    post('/api/rotate', {'session_id': sid, 'page_id': page_id, 'direction': 90})
    recovery.flush_all()
    rid = entry.sessions[sid].get('_rec_id')
    assert not (rid and os.path.isdir(recovery._doc_dir(rid))), 'plaintext on disk'

    out = pypdf.PdfReader(io.BytesIO(_save(post, sid, tmp_path / 'out.pdf')))
    assert out.is_encrypted and out.decrypt('') == 0 and out.decrypt('pw')


def test_splitting_a_protected_document_protects_both_halves(post, tmp_path):
    sid, ids = _open(post, tmp_path, _linked_doc())
    post('/api/set_password', {'session_id': sid, 'password': 'pw'})
    new = post('/api/split_from', {'session_id': sid, 'page_id': ids[2]}).get_json()['session_id']
    assert entry.sessions[new]['password'] == 'pw'


@pytest.mark.parametrize('route', ['/api/save', '/api/save_blob'])
def test_a_failed_encryption_is_an_error_not_an_open_file(post, tmp_path, monkeypatch, route):
    sid, _ = _open(post, tmp_path, _linked_doc())
    entry.sessions[sid]['password'] = 'pw'
    out = tmp_path / 'out.pdf'
    out.write_bytes(b'previous contents')

    def boom(*a, **k):
        raise RuntimeError('no crypto')
    monkeypatch.setattr(pypdf.PdfWriter, 'encrypt', boom)
    r = post(route, {'session_id': sid, 'save_path': str(out)})
    assert r.status_code == 500 and 'password' in r.get_json()['error']
    assert out.read_bytes() == b'previous contents'


# ── writing the file ────────────────────────────────────────────────────────

def test_a_failed_write_leaves_the_original_alone(post, tmp_path, monkeypatch):
    sid, _ = _open(post, tmp_path, _linked_doc())
    out = tmp_path / 'sub' / 'out.pdf'
    out.parent.mkdir()
    out.write_bytes(b'the original')

    def full(fd):
        raise OSError(28, 'No space left on device')
    monkeypatch.setattr(pdf_core.os, 'fsync', full)
    r = post('/api/save', {'session_id': sid, 'save_path': str(out)})
    assert 'No space left' in r.headers['X-Save-Error']
    assert out.read_bytes() == b'the original'
    assert os.listdir(out.parent) == ['out.pdf'], 'temporary file left behind'


def test_the_in_place_fallback_restores_on_failure(tmp_path, monkeypatch):
    """Some targets can be written but not replaced (open in another program)."""
    out = tmp_path / 'out.pdf'
    out.write_bytes(b'the original')

    def locked(a, b):
        raise PermissionError(13, 'in use')
    monkeypatch.setattr(pdf_core.os, 'replace', locked)
    save_pdf._write_file_atomic(str(out), b'new')
    assert out.read_bytes() == b'new'

    calls = []

    def second_fails(fd):
        calls.append(fd)
        if len(calls) == 2:              # 1 = the temporary file, 2 = in place
            raise OSError(28, 'No space left on device')
    monkeypatch.setattr(pdf_core.os, 'fsync', second_fails)
    with pytest.raises(OSError):
        save_pdf._write_file_atomic(str(out), b'much longer than before')
    assert out.read_bytes() == b'new'
    assert os.listdir(tmp_path) == ['out.pdf']


# ── printing ────────────────────────────────────────────────────────────────

def _ink(data, box):
    """Dark pixels inside a (x0, y0, x1, y1) box, y down, with forms drawn."""
    import pypdfium2 as pdfium
    from pdf.ocr_utils import _NATIVE_LOCK
    with _NATIVE_LOCK:
        doc = pdfium.PdfDocument(data)
        try:
            doc.init_forms()
            img = doc[0].render(scale=1, may_draw_forms=True).to_pil().convert('L')
        finally:
            doc.close()
    return sum(1 for v in img.crop(box).tobytes() if v < 128)


def test_print_includes_filled_form_values(post, tmp_path):
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(W, H))
    field = pdf.make_indirect(pikepdf.Dictionary(
        Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Widget, FT=pikepdf.Name.Tx,
        T=pikepdf.String('who'), F=4, Rect=[50, 500, 350, 530],
        DA=pikepdf.String('/Helv 18 Tf 0 g')))
    pdf.pages[0].Annots = pikepdf.Array([field])
    pdf.Root.AcroForm = pikepdf.Dictionary(Fields=[field])
    sid, ids = _open(post, tmp_path, _bytes(pdf))
    fid = entry.sessions[sid]['pages'][0]['form_fields'][0]['id']

    box = (50, 70, 350, 100)
    empty = post('/api/viewer/pdf', {'session_id': sid}).data
    assert post('/api/viewer/fill_form',
                {'session_id': sid, 'values': {fid: 'ZEBRA99'}}).status_code == 200
    for body in ({'session_id': sid}, {'session_id': sid, 'pages': ids}):
        printed = post('/api/viewer/pdf', body).data
        assert _ink(printed, box) > _ink(empty, box) + 100


def test_print_of_a_protected_document_is_not_encrypted(post, tmp_path):
    """The print engine has nobody to ask for the password."""
    sid, _ = _open(post, tmp_path, _linked_doc())
    entry.sessions[sid]['password'] = 'pw'
    data = post('/api/viewer/pdf', {'session_id': sid}).data
    assert not pypdf.PdfReader(io.BytesIO(data)).is_encrypted


# ── header / footer ─────────────────────────────────────────────────────────

def _hf(post, sid, header='', footer=''):
    r = post('/api/header_footer', {'session_id': sid, 'header': {'left': header},
                                    'footer': {'left': footer}, 'size': 12, 'margin': 20})
    assert r.status_code == 200
    return r.get_json()


def _page_doc(rotate=0, crop=None, n=1):
    pdf = pikepdf.new()
    for _ in range(n):
        page = pdf.add_blank_page(page_size=(W, H))
        page.Rotate = rotate
        if crop:
            page.CropBox = pikepdf.Array(crop)
        page.Contents = pdf.make_stream(b'0 0 1 rg 190 290 20 20 re f')
    return _bytes(pdf)


def test_accented_header_text_is_exact(post, tmp_path):
    text = 'Geprüft é ñ ß à – € “x” (a\\b)'
    sid, _ = _open(post, tmp_path, _page_doc())
    _hf(post, sid, header=text)
    data = _save(post, sid, tmp_path / 'out.pdf')
    assert text in pypdf.PdfReader(io.BytesIO(data)).pages[0].extract_text()
    import pypdfium2 as pdfium
    from pdf.ocr_utils import _NATIVE_LOCK
    with _NATIVE_LOCK:
        doc = pdfium.PdfDocument(data)
        try:
            assert text in doc[0].get_textpage().get_text_range()
        finally:
            doc.close()


@pytest.mark.parametrize('crop', [None, [50, 80, 350, 500]])
@pytest.mark.parametrize('rotate', [0, 90, 180, 270])
def test_header_is_top_left_as_displayed(post, tmp_path, rotate, crop):
    sid, _ = _open(post, tmp_path, _page_doc(rotate, crop))
    _hf(post, sid, header='HHHHH')
    data = entry.sessions[sid]['pages'][0]['pdf_bytes']
    # 5 capital H at 12pt: ~43 wide, ~9 tall, 20pt in from the top-left corner.
    assert _ink(data, (18, 20, 66, 36)) > 60
    assert _ink(data, (18, 36, 66, 90)) == 0, 'running down the page, not across'


def test_header_is_one_undo_step_for_the_whole_document(post, tmp_path):
    sid, ids = _open(post, tmp_path, _page_doc(n=40))     # above the 30-entry cap
    before = [p['pdf_bytes'] for p in entry.sessions[sid]['pages']]
    res = _hf(post, sid, footer='{page} / {total}')
    assert res['undo_count'] == 1 and len(res['updated']) == 40 and not res['failed']
    after = [p['pdf_bytes'] for p in entry.sessions[sid]['pages']]
    assert all(a != b for a, b in zip(after, before))

    undone = post('/api/viewer/undo', {'session_id': sid}).get_json()
    assert [undone['page_id']] + [o['page_id'] for o in undone['also']] == ids
    assert [p['pdf_bytes'] for p in entry.sessions[sid]['pages']] == before
    assert (undone['undo_count'], undone['redo_count']) == (0, 1)

    post('/api/viewer/redo', {'session_id': sid})
    assert [p['pdf_bytes'] for p in entry.sessions[sid]['pages']] == after


def test_undo_after_a_split_only_touches_the_pages_left(post, tmp_path):
    sid, ids = _open(post, tmp_path, _page_doc(n=3))
    before = entry.sessions[sid]['pages'][1]['pdf_bytes']
    _hf(post, sid, header='X')
    post('/api/split_from', {'session_id': sid, 'page_id': ids[2]})
    undone = post('/api/viewer/undo', {'session_id': sid}).get_json()
    assert [undone['page_id']] + [o['page_id'] for o in undone['also']] == ids[:2]
    assert entry.sessions[sid]['pages'][1]['pdf_bytes'] == before


def test_header_keeps_content_it_cannot_decode(post, tmp_path):
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(W, H))
    page.Contents = pikepdf.Stream(pdf, b'not really compressed')
    page.Contents.write(b'undecodable-payload', filter=pikepdf.Name('/NoSuchFilter'))
    buf = io.BytesIO()
    pdf.save(buf, compress_streams=False)
    sid, _ = _open(post, tmp_path, _page_doc())
    entry.sessions[sid]['pages'][0]['pdf_bytes'] = buf.getvalue()
    _hf(post, sid, header='X')
    assert b'undecodable-payload' in entry.sessions[sid]['pages'][0]['pdf_bytes']


if __name__ == '__main__':
    raise SystemExit(pytest.main([__file__, '-q']))
