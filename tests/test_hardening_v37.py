"""Security and reliability fixes in v3.7: who may talk to the local server,
what a page can make it open or delete, Office macros, passwords typed wrongly,
copies of opened files, and the native lock during Word export."""
import io
import os
import sys
import types
import pathlib

import pikepdf
import pypdf
import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / 'src' / 'backend'))

import entry                                                   # noqa: E402
from bootstrap import recovery                                 # noqa: E402
from pdf import pdf_core, ocr_utils                            # noqa: E402
from pdf import convert  # noqa: E402
from pdf import open_pdf  # noqa: E402
from pdf import save_pdf  # noqa: E402

FIXTURE = pathlib.Path(__file__).resolve().parent / 'fixtures' / 'text_page.pdf'


@pytest.fixture()
def client():
    entry.app.config['TESTING'] = True
    with entry.app.test_client() as c:
        yield c


def post(client, url, body, **headers):
    return client.post(url, json=body, headers={'X-App-Token': entry.APP_TOKEN, **headers})


def protected(password='right'):
    buf = io.BytesIO()
    with pikepdf.open(FIXTURE) as pdf:
        pdf.docinfo['/Title'] = 'Kept title'
        with pdf.open_outline() as o:
            o.root.append(pikepdf.OutlineItem('Kept bookmark', 0))
        pdf.save(buf, encryption=pikepdf.Encryption(user=password, owner=password))
    return buf.getvalue()


def upload(client, data, name='secret.pdf', **form):
    r = client.post('/api/upload', data={'files': (io.BytesIO(data), name), **form},
                    headers={'X-App-Token': entry.APP_TOKEN})
    assert r.status_code == 200
    return r.get_json()


def uploaded_copies():
    return set(os.listdir(pdf_core.UPLOAD_FOLDER))


# ── who may talk to the server ───────────────────────────────────────────────

@pytest.mark.parametrize('host', ['evil.example', 'evil.example:49371',
                                  '127.0.0.1.evil.example', 'localhost.evil.example'])
def test_a_foreign_host_name_cannot_read_the_page_or_its_token(client, host):
    r = client.get('/', headers={'Host': host})
    assert r.status_code == 403
    assert entry.APP_TOKEN.encode() not in r.data


@pytest.mark.parametrize('host', ['127.0.0.1:49371', 'localhost:49371', 'localhost'])
def test_our_own_host_names_are_served(client, host):
    assert client.get('/', headers={'Host': host}).status_code == 200


@pytest.mark.parametrize('origin', ['http://localhost.evil.example:80', 'http://127.0.0.1:1@evil.example',
                                    'null', 'https://evil.example'])
def test_lookalike_origins_are_refused(client, origin):
    assert post(client, '/api/recovery/list', {}, Origin=origin).status_code == 403


# ── the download link ────────────────────────────────────────────────────────

@pytest.mark.parametrize('url,ok', [
    ('https://sourceforge.net/projects/patchworkpdf/files/', True),
    ('https://downloads.sourceforge.net/x.exe', True),
    ('https://evil.example/?sourceforge.net/', False),
    ('https://sourceforge.net.evil.example/', False),
    ('https://notsourceforge.net/', False),
    ('https://user@evil.example\\.sourceforge.net/', False),
    ('https://evil.example\\.sourceforge.net/', False),
    ('http://sourceforge.net/', False),
    ('file:///c:/sourceforge.net/', False),
])
def test_only_sourceforge_opens(client, monkeypatch, url, ok):
    opened = []
    import webbrowser
    monkeypatch.setattr(webbrowser, 'open', opened.append)
    r = post(client, '/api/open_external', {'url': url})
    assert (r.status_code == 200) is ok
    assert opened == ([url] if ok else [])


# ── recovery store ───────────────────────────────────────────────────────────

@pytest.fixture()
def store(tmp_path, monkeypatch):
    root = tmp_path / 'state' / 'recovery'
    root.mkdir(parents=True)
    monkeypatch.setattr(recovery, '_root', lambda: str(root))
    return root


@pytest.mark.parametrize('doc_id', ['..', '../victim', '..\\victim', '.', 'ABSOLUTE', ['x'], 5])
def test_clearing_recovery_cannot_delete_other_folders(client, store, doc_id):
    victim = store.parent / 'victim'
    victim.mkdir()
    (victim / 'keep.txt').write_text('x')
    (store / 'a').mkdir()
    post(client, '/api/recovery/clear',
         {'docId': str(victim) if doc_id == 'ABSOLUTE' else doc_id})
    assert (victim / 'keep.txt').exists()
    assert (store / 'a').exists()


def test_a_snapshot_taken_before_a_save_is_not_written_after_it(store):
    page = {'id': 'p1', 'pdf_bytes': b'x'}
    sess = {'pages': [page], '_rec_id': 'abc'}
    snap = recovery._snapshot(sess, {'p1'})
    recovery.clear(sess)                       # Save lands before the writer does
    recovery._flush(snap)
    assert not (store / 'abc').exists()
    recovery._flush(recovery._snapshot(sess, {'p1'}))      # later edits still count
    assert (store / 'abc').exists()

    snap = recovery._snapshot(sess, {'p1'})
    recovery.purge_all()
    recovery._flush(snap)
    assert not (store / 'abc').exists()


# ── passwords ────────────────────────────────────────────────────────────────

def test_a_wrong_password_can_be_corrected(client):
    before = uploaded_copies()
    ref = upload(client, protected())['password_required'][0]['ref']
    for wrong in ('', 'wrong', 'still wrong'):
        r = post(client, '/api/retry_encrypted', {'ref': ref, 'password': wrong})
        assert r.status_code == 400 and r.get_json()['error'] == 'Incorrect password'
    r = post(client, '/api/retry_encrypted', {'ref': ref, 'password': 'right'})
    assert r.status_code == 200
    d = r.get_json()
    sess = pdf_core.sessions[d['session_id']]
    assert len(d['pages']) == len(sess['pages']) == 2
    assert sess['password'] == 'right'
    assert [b['title'] for b in sess['bookmarks']] == ['Kept bookmark']
    assert sess['metadata']['title'] == 'Kept title'
    assert uploaded_copies() == before, 'the uploaded copy is no longer needed'
    assert post(client, '/api/retry_encrypted',
                {'ref': ref, 'password': 'right'}).status_code == 400, 'used up'


def test_a_double_clicked_protected_file_keeps_bookmarks_and_properties(tmp_path):
    path = tmp_path / 's.pdf'
    path.write_bytes(protected())
    pdf_core.sessions['hv37'] = {'pages': [], 'first_file_path': str(path)}
    open_pdf._preload_file(str(path), 'hv37', password='right')
    sess = pdf_core.sessions.pop('hv37')
    out = pypdf.PdfReader(io.BytesIO(save_pdf._build_merged_pdf(sess, sess['pages'])))
    assert out.is_encrypted and out.decrypt('right')
    assert [o.title for o in out.outline] == ['Kept bookmark']
    assert out.metadata.title == 'Kept title'


def test_a_failed_password_leaves_no_session_behind(client):
    ref = upload(client, protected())['password_required'][0]['ref']
    before = set(pdf_core.sessions)
    post(client, '/api/retry_encrypted', {'ref': ref, 'password': 'wrong'})
    assert set(pdf_core.sessions) == before


# ── copies of opened files ───────────────────────────────────────────────────

def test_an_uploaded_copy_is_deleted_once_loaded(client):
    before = uploaded_copies()
    d = upload(client, FIXTURE.read_bytes(), 'plain.pdf')
    assert d['pages'] and uploaded_copies() == before


def test_only_folders_of_dead_runs_are_swept(tmp_path, monkeypatch):
    import psutil
    mine = tmp_path / f'patchworkpdf-upload-{os.getpid()}-a'
    dead, live, other = (tmp_path / n for n in (
        'patchworkpdf-upload-111-a', 'patchworkpdf-upload-222-a', 'somebody-else'))
    for d in (mine, dead, live, other):
        d.mkdir()
        (d / 'f.pdf').write_bytes(b'x')
    monkeypatch.setattr(pdf_core, 'UPLOAD_FOLDER', str(mine))
    monkeypatch.setattr(psutil, 'pid_exists', lambda pid: pid == 222)
    pdf_core.remove_stale_upload_folders()
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
        [mine.name, live.name, other.name])
    pdf_core.remove_upload_folder()
    assert not mine.exists()


# ── Office ───────────────────────────────────────────────────────────────────

@pytest.mark.skipif(sys.platform != 'win32', reason='COM is Windows only')
@pytest.mark.parametrize('ext,collection', [('.docx', 'Documents'), ('.xlsx', 'Workbooks')])
def test_office_opens_files_with_macros_off_in_its_own_copy(tmp_path, monkeypatch, ext, collection):
    client_mod = pytest.importorskip('win32com.client')
    seen = {}

    class Doc:
        def SaveAs(self, path, FileFormat): open(path, 'wb').write(b'%PDF-')
        def ExportAsFixedFormat(self, _t, path, *a): open(path, 'wb').write(b'%PDF-')
        def Close(self, _save): pass

    class App:
        AutomationSecurity = 1                       # Office's own default: run them
        def __init__(self): setattr(self, collection, types.SimpleNamespace(Open=self._open))
        def _open(self, path, **kw):
            seen['security'] = self.AutomationSecurity
            return Doc()
        def Quit(self): seen['quit'] = True

    def shared(*_a):
        raise AssertionError('Dispatch can return the copy the user is working in')
    monkeypatch.setattr(client_mod, 'Dispatch', shared)
    monkeypatch.setattr(client_mod, 'DispatchEx', lambda _name: App())
    src = tmp_path / ('a' + ext)
    src.write_bytes(b'x')
    assert convert._office_to_pdf_via_com(str(src)) == b'%PDF-'
    assert seen == {'security': 3, 'quit': True}


def test_the_office_debug_route_is_gone(client):
    r = client.get('/api/diag_office', headers={'X-App-Token': entry.APP_TOKEN})
    assert r.status_code == 404


# ── Word export ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize('editable', [True, False])
def test_word_export_holds_the_native_lock(client, monkeypatch, editable):
    import pypdfium2
    sid = upload(client, FIXTURE.read_bytes(), 'plain.pdf')['session_id']
    held = []
    real = pypdfium2.PdfDocument.__getitem__
    monkeypatch.setattr(pypdfium2.PdfDocument, '__getitem__', lambda self, i: (
        held.append(ocr_utils._NATIVE_LOCK._is_owned()), real(self, i))[1])
    r = post(client, '/api/export_doc', {'session_id': sid, 'format': 'word', 'editable': editable})
    assert r.status_code == 200 and r.data[:2] == b'PK'
    assert held and all(held)


if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-q']))
