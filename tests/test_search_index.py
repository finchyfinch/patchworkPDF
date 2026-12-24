"""Search reads each page once and keeps what it learned (pdf/page_search.py),
and a slow old search neither delays nor replaces a newer one."""
import io
import pathlib
import sys
import threading

import pypdf
import pypdf.annotations
import pypdfium2
import pytest
from reportlab.pdfgen import canvas

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'src' / 'backend'))

import entry                                                   # noqa: E402
from pdf import page_search                                    # noqa: E402

W, H = 400, 500


def _page(text, n=0):
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(W, H))
    c.drawString(50, 400, f'{text} number {n}')
    c.showPage()
    c.save()
    return buf.getvalue()


def _with_note(pdf_bytes, text):
    w = pypdf.PdfWriter(clone_from=pypdf.PdfReader(io.BytesIO(pdf_bytes)))
    w.add_annotation(0, pypdf.annotations.Text(rect=(100, 100, 120, 120), text=text))
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


@pytest.fixture()
def doc():
    session = {'pages': [{'id': f'p{i}', 'pdf_bytes': _page('Valve housing', i),
                          'width_pts': W, 'height_pts': H} for i in range(4)],
               'first_file_path': None}
    entry.sessions['search-index'] = session
    yield session
    entry.sessions.pop('search-index', None)


@pytest.fixture()
def post():
    entry.app.config['TESTING'] = True
    with entry.app.test_client() as c:
        yield lambda url, **body: c.post(
            url, json={'session_id': 'search-index', **body},
            headers={'X-App-Token': entry.APP_TOKEN}).get_json()


def _count_opens(monkeypatch):
    opened = []
    real = pypdfium2.PdfDocument

    def spy(*a, **k):
        opened.append(1)
        return real(*a, **k)
    monkeypatch.setattr(pypdfium2, 'PdfDocument', spy)
    return opened


def test_a_page_is_opened_once_however_often_it_is_searched(doc, monkeypatch):
    opened = _count_opens(monkeypatch)
    assert page_search.search_document(doc, 'nowhere') == []
    assert len(opened) == 4
    assert page_search.search_document(doc, 'nothing') == []
    assert len(opened) == 4
    assert len(page_search.search_document(doc, 'valve')) == 4
    again = len(opened)
    assert len(page_search.search_document(doc, 'housing')) == 4
    assert len(opened) == again


def test_clicking_into_the_box_reads_the_pages_ahead(doc, post, monkeypatch):
    opened = _count_opens(monkeypatch)
    assert post('/api/viewer/prepare_search')['ok']
    assert len(opened) == 4
    assert len(post('/api/viewer/search', query='valve')['matches']) == 4
    assert len(opened) == 4


def test_preparing_gives_way_to_a_search(doc, monkeypatch):
    real = page_search.PageIndex

    def search_arrives(*args):
        doc['_search_cache'].newest = object()
        return real(*args)
    monkeypatch.setattr(page_search, 'PageIndex', search_arrives)
    page_search.prepare(doc)
    assert len(doc['_search_cache'].pages) == 1


def test_a_changed_page_is_read_again(doc):
    assert len(page_search.search_document(doc, 'valve')) == 4
    doc['pages'][1]['pdf_bytes'] = _page('Pump casing')
    assert [m['page_idx'] for m in page_search.search_document(doc, 'valve')] == [0, 2, 3]
    assert [m['page_idx'] for m in page_search.search_document(doc, 'pump')] == [1]


def test_a_deleted_page_is_forgotten(doc):
    page_search.search_document(doc, 'valve')
    del doc['pages'][0]
    assert [m['page_id'] for m in page_search.search_document(doc, 'valve')] == ['p1', 'p2', 'p3']
    assert set(doc['_search_cache'].pages) == {'p1', 'p2', 'p3'}


def test_a_note_added_after_a_search_is_found(doc, post):
    assert post('/api/viewer/search', query='gasket')['matches'] == []
    doc['pages'][2]['pdf_bytes'] = _with_note(doc['pages'][2]['pdf_bytes'], 'Replace   the gasket')
    found = post('/api/viewer/search', query='the gasket')
    assert [m['page_id'] for m in found['matches']] == ['p2']
    assert found['matches'][0]['rects'][0]['annotation'] is True


def test_the_match_sits_on_the_word(doc):
    rect = page_search.search_document(doc, 'housing')[0]['rects'][0]
    assert 70 < rect['x'] < 90 and 395 < rect['y'] < 402
    assert 35 < rect['w'] < 50 and 5 < rect['h'] < 16


def test_a_newer_search_stops_an_older_one(doc, monkeypatch):
    real, got = page_search.PageIndex, {}

    def newer_arrives(pdf_bytes, query=None, ahead=False):
        if query == 'val' and 'new' not in got:
            got['new'] = threading.Thread(
                target=lambda: got.update(found=page_search.search_document(doc, 'valve')))
            before = doc['_search_cache'].newest
            got['new'].start()
            for _ in range(1000):
                if doc['_search_cache'].newest is not before:
                    break
                threading.Event().wait(.005)
        return real(pdf_bytes, query, ahead)
    monkeypatch.setattr(page_search, 'PageIndex', newer_arrives)
    assert page_search.search_document(doc, 'val') is None
    got['new'].join(10)
    assert len(got['found']) == 4


def test_the_cache_is_counted_in_diagnostics(doc):
    from services import diagnostics
    page_search.search_document(doc, 'valve')
    assert diagnostics._deep_bytes(doc['_search_cache']) > 100


# ── AES-256 R6 ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize('password', ['secret', 'pässwörd'])
def test_protected_files_use_the_current_standard_and_open_elsewhere(password):
    import pikepdf
    from pdf.save_pdf import _encrypt_pdf_bytes
    out = _encrypt_pdf_bytes(_page('Private'), password)
    enc = pypdf.PdfReader(io.BytesIO(out)).trailer['/Encrypt'].get_object()
    assert (enc['/V'], enc['/R']) == (5, 6)
    with pikepdf.open(io.BytesIO(out), password=password) as pdf:
        assert len(pdf.pages) == 1
    opened = pypdfium2.PdfDocument(out, password=password)
    try:
        assert 'Private' in opened[0].get_textpage().get_text_range()
    finally:
        opened.close()
    for wrong in ('', 'nope'):
        with pytest.raises(pikepdf.PasswordError):
            pikepdf.open(io.BytesIO(out), password=wrong)


def test_a_file_saved_by_an_older_version_opens_and_is_upgraded(tmp_path, post):
    w = pypdf.PdfWriter(clone_from=pypdf.PdfReader(io.BytesIO(_page('Older'))))
    w.encrypt(user_password='pw', owner_password='pw', algorithm='AES-256-R5')
    path, out = tmp_path / 'old.pdf', tmp_path / 'new.pdf'
    w.write(str(path))
    d = post('/api/open_paths', session_id=None, paths=[str(path)], password='pw')
    assert len(d['pages']) == 1, d
    assert post('/api/save', session_id=d['session_id'], save_path=str(out))['success']
    r = pypdf.PdfReader(str(out))
    assert r.trailer['/Encrypt'].get_object()['/R'] == 6 and r.decrypt('pw')
