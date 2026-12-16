"""About > Diagnostics (v3.6): the backend routes and the timed pdfium lock.

What has to hold:
  * every /api/diagnostics/ route is behind the per-launch token like any API;
  * the per-document figures count the data a session actually holds;
  * the log tail is incremental, returns whole lines only, and survives the
    rotating handler swapping the file underneath it;
  * the support bundle is written only to a .zip the user chose;
  * `_NATIVE_LOCK` is still a reentrant lock with `_is_owned()` (other suites
    and every pdfium call depend on that), and it counts waits correctly.
"""
import io
import os
import threading
import time
import zipfile

import _bootstrap  # noqa: F401  (path setup)

import pytest

import entry
from services import diagnostics
from pdf.timed_lock import TimedRLock


@pytest.fixture()
def client():
    entry.app.config['TESTING'] = True
    with entry.app.test_client() as c:
        yield c


H = {'X-App-Token': entry.APP_TOKEN}


def test_every_route_needs_the_token(client):
    for url in ('/api/diagnostics/info', '/api/diagnostics/stats',
                '/api/diagnostics/log', '/api/diagnostics/bundle'):
        assert client.get(url).status_code == 403, url
    for url in ('/api/diagnostics/log_level', '/api/diagnostics/gc',
                '/api/diagnostics/open_log_folder', '/api/diagnostics/bundle'):
        assert client.post(url, json={}).status_code == 403, url


def test_info_and_stats_answer(client):
    info = client.get('/api/diagnostics/info', headers=H).get_json()
    assert info['app_version'] == entry._app_version()
    assert info['build'] in ('source', 'installed', 'flatpak')
    assert 'pypdfium2' in info['libraries']
    stats = client.get('/api/diagnostics/stats', headers=H).get_json()
    for key in ('process', 'sessions', 'render_lock', 'requests', 'storage'):
        assert key in stats
    assert stats['render_lock']['name'] == 'pdfium'


def test_documents_are_measured_by_the_data_they_hold(client):
    sid = 'diag-test-session'
    entry.sessions[sid] = {
        'pages': [{'id': 'p1', 'filename': 'a.pdf', 'pdf_bytes': b'x' * 1000,
                   'thumbnail': 'y' * 200},
                  {'id': 'p2', 'filename': 'a.pdf', 'pdf_bytes': b'x' * 3000}],
        'annot_undo': [('p1', b'z' * 500, {})],
        'annot_redo': [],
        'first_file_path': os.path.join('somewhere', 'report.pdf'),
        '_lock': threading.RLock(),
    }
    try:
        rows = client.get('/api/diagnostics/stats', headers=H).get_json()['sessions']
        row = next(r for r in rows if r['session_id'] == sid)
        assert row['label'] == 'report.pdf'
        assert row['pages'] == 2
        assert row['page_bytes'] == 4000
        assert row['thumbnail_bytes'] == 200
        assert row['undo_entries'] == 1
        assert row['undo_bytes'] >= 500
        assert row['total_bytes'] >= 4700
    finally:
        entry.sessions.pop(sid, None)


def test_requests_are_timed_but_diagnostics_polls_are_not(client):
    before = diagnostics._request_stats()['total']
    client.get('/api/ping')
    client.get('/api/diagnostics/stats', headers=H)
    assert diagnostics._request_stats()['total'] == before + 1


# ── log tail ──────────────────────────────────────────────────────────────────
@pytest.fixture()
def logfile(tmp_path, monkeypatch):
    p = tmp_path / 'logfile.log'
    monkeypatch.setattr(diagnostics, '_log_path', lambda: str(p))
    return p


def test_the_tail_starts_on_a_whole_line(logfile, monkeypatch):
    monkeypatch.setattr(diagnostics, '_LOG_INITIAL_BYTES', 30)
    logfile.write_bytes(b'first line is long enough\nsecond\nthird\n')
    text, off, size, rotated = diagnostics._read_log(-1)
    assert text == 'second\nthird\n'
    assert off == size and not rotated


def test_reads_are_incremental_and_skip_a_half_written_line(logfile):
    logfile.write_bytes(b'one\ntwo\n')
    text, off, _, _ = diagnostics._read_log(-1)
    assert text == 'one\ntwo\n'
    with open(logfile, 'ab') as f:
        f.write(b'three\nfou')
    text, off2, _, _ = diagnostics._read_log(off)
    assert text == 'three\n'
    with open(logfile, 'ab') as f:
        f.write(b'r\n')
    text, _, _, _ = diagnostics._read_log(off2)
    assert text == 'four\n'


def test_a_rotated_log_is_read_from_the_top(logfile):
    logfile.write_bytes(b'a' * 100 + b'\n')
    _, off, _, _ = diagnostics._read_log(-1)
    logfile.write_bytes(b'new\n')                 # the handler rolled over
    text, _, _, rotated = diagnostics._read_log(off)
    assert rotated and text == 'new\n'


def test_the_log_route_returns_text_and_an_offset(client, logfile):
    logfile.write_bytes('2026-01-01 00:00:00  INFO      [x]  héllo\n'.encode('utf-8'))
    d = client.get('/api/diagnostics/log?offset=-1', headers=H).get_json()
    assert 'héllo' in d['text'] and d['offset'] == os.path.getsize(logfile)


# ── actions ───────────────────────────────────────────────────────────────────
def test_log_level_accepts_only_debug_and_info(client):
    import logging
    root = logging.getLogger()
    old = root.level
    try:
        assert client.post('/api/diagnostics/log_level', json={'level': 'CRITICAL'},
                           headers=H).status_code == 400
        assert client.post('/api/diagnostics/log_level', json={'level': 'debug'},
                           headers=H).status_code == 200
        assert root.level == logging.DEBUG
    finally:
        root.setLevel(old)


def test_bundle_is_a_zip_with_no_documents(client, logfile, tmp_path):
    logfile.write_bytes(b'line\n')
    r = client.get('/api/diagnostics/bundle', headers=H)
    assert r.status_code == 200
    names = zipfile.ZipFile(io.BytesIO(r.data)).namelist()
    assert 'environment.json' in names and 'logfile.log' in names
    assert not any(n.lower().endswith('.pdf') for n in names)

    assert client.post('/api/diagnostics/bundle', json={'path': str(tmp_path / 'x.pdf')},
                       headers=H).status_code == 400
    dest = tmp_path / 'support.zip'
    assert client.post('/api/diagnostics/bundle', json={'path': str(dest)},
                       headers=H).status_code == 200
    assert zipfile.is_zipfile(dest)


# ── the timed lock ────────────────────────────────────────────────────────────
def test_the_native_lock_is_still_a_reentrant_lock():
    from pdf.ocr_utils import _NATIVE_LOCK
    assert isinstance(_NATIVE_LOCK, TimedRLock)
    assert not _NATIVE_LOCK._is_owned()
    with _NATIVE_LOCK:
        with _NATIVE_LOCK:
            assert _NATIVE_LOCK._is_owned()
        assert _NATIVE_LOCK._is_owned()
    assert not _NATIVE_LOCK._is_owned()


def test_the_lock_counts_outermost_acquisitions_and_waits():
    lk = TimedRLock('t')
    with lk:
        with lk:
            pass
    s = lk.stats()
    assert s['acquisitions'] == 1 and s['contended'] == 0

    held = threading.Event()
    done = threading.Event()

    def holder():
        with lk:
            held.set()
            time.sleep(0.15)
        done.set()

    threading.Thread(target=holder).start()
    held.wait(2)
    with lk:
        pass
    done.wait(2)
    s = lk.stats()
    assert s['acquisitions'] == 3
    assert s['contended'] == 1
    assert s['wait_max_ms'] >= 50


def test_a_nonblocking_acquire_on_a_held_lock_fails():
    lk = TimedRLock()
    got = []
    with lk:
        t = threading.Thread(target=lambda: got.append(lk.acquire(blocking=False)))
        t.start(); t.join()
    assert got == [False]
    with pytest.raises(RuntimeError):
        lk.release()


if __name__ == '__main__':
    import sys
    sys.exit(_bootstrap.run_module_tests(dict(globals())))
