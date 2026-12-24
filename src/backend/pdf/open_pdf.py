"""Opening a document: reading or converting the file, passwords, and splitting
it into the per-page PDFs a session holds."""
from pypdf.constants import UserAccessPermissions as _AccessPermissions
from services import error_text as _error_text
import io
import logging
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import pypdf
from pdf import form_utils as _form_utils
from pdf import link_dests as _link_dests
from pdf.convert import NON_PDF_EXTENSIONS, _convert_to_pdf_bytes
from pdf.doc_info import _read_outline_bookmarks, _store_metadata, _write_outlines
from pdf.pdf_core import (_encode_thumbnail, _encrypted_refs, _fs_path, _page_dimensions,
                          _thumbnail_image, sessions, set_progress)

logger = logging.getLogger(__name__)


def _cache_named_destinations(reader):
    """Make `reader.named_destinations` parse the name tree once, not per link.

    pypdf's `PdfWriter.add_page` resolves every named-destination link on the
    page through `source_reader.named_destinations`, a property that re-walks
    the document's whole /Dests name tree on each access. Splitting a document
    page by page therefore costs (internal links) x (named destinations): a
    180-page manual with 432 internal links and 8,797 named destinations took
    ~40 s to open, nearly all of it here; with this cache, ~1 s, with
    byte-identical page output. A reader's name tree never changes, so caching
    the full walk is safe. Only the full-tree call (no arguments) is cached;
    pypdf's recursive calls for sub-trees pass through. Returns the reader.
    """
    orig = getattr(reader, '_get_named_destinations', None)
    if orig is None or getattr(orig, '_pw_cached', False):
        return reader
    memo = {}

    def cached(*args, **kwargs):
        if args or kwargs:
            return orig(*args, **kwargs)
        if 'all' not in memo:
            memo['all'] = orig()
        return memo['all']

    cached._pw_cached = True
    reader._get_named_destinations = cached
    return reader


def _get_decrypted_pdf_bytes(reader):
    """Write all pages from an already-decrypted PdfReader into fresh, unencrypted bytes.
    Used after reader.decrypt() so downstream code (pypdfium2, form_utils) can
    work with the plain PDF without needing a password."""
    _cache_named_destinations(reader)
    # pypdf carries a named link over but drops where on the page it lands.
    ids = [str(i) for i in range(len(reader.pages))]
    _link_dests.mark_links(reader, ids)
    w = pypdf.PdfWriter()
    for page in reader.pages:
        w.add_page(page)
    _link_dests.restore_links(w, ids)
    # Bookmarks and document properties live outside the pages; without them here
    # they were gone from the session, and from the file at the next Save.
    try:
        if reader.metadata:
            w.add_metadata({k: str(v) for k, v in reader.metadata.items() if v is not None})
    except Exception as e:
        logger.info(f'[decrypt] document properties not carried over: {e}')
    _write_outlines(w, {'pages': [{'id': i} for i in ids],
                        'bookmarks': _read_outline_bookmarks(reader, dict(enumerate(ids)))})
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def _open_encrypted_reader(reader, password):
    """Try to open an encrypted PdfReader with `password` (may be '').

    Returns (opened, restricted, is_open_password):
      opened           — False when the password was rejected and the caller must
                         ask the operator for one.
      restricted       — True when the file opened with user rights only, and its
                         permissions deny modification.  Viewing is fine; editing
                         stays off until the owner password is supplied.
      is_open_password — True when the document cannot be opened without a
                         password, so `password` must be preserved and re-applied
                         on save.

    Many PDFs (manuals, forms, datasheets) carry an owner password only: the user
    password is empty, so they open without any prompt and merely restrict what
    may be changed.  Those must never trigger a password prompt on open.

    Being told "owner" does NOT mean the file opens freely: when the user and
    owner passwords are the same (every file this app protects), pypdf reports
    OWNER.  Taking that for "no open password" saved the file unprotected and
    let its plaintext into the recovery store, so ask the file itself."""
    needs_password = reader.decrypt('') == 0
    result = reader.decrypt(password)
    if result == 0:
        return False, False, False
    if result == pypdf.PasswordType.OWNER_PASSWORD:
        # Owner rights — every restriction is lifted.
        return True, False, needs_password
    perms = reader.user_access_permissions
    restricted = perms is not None and not (perms & _AccessPermissions.MODIFY)
    return True, restricted, bool(password)


def _read_source(path):
    """The file as PDF bytes; anything that is not a PDF is converted first."""
    if os.path.splitext(path)[1].lower() == '.pdf':
        with open(_fs_path(path), 'rb') as f:
            return f.read()
    return _convert_to_pdf_bytes(path)


def _decrypted(pdf_bytes, password):
    """(reader, bytes) of an unprotected copy, for a password known to work.

    Thumbnails and form fields are read by pdfium and pikepdf, which need plain
    bytes.  pypdf changes the reader it decrypts, so start from a fresh one."""
    reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
    reader.decrypt(password)
    pdf_bytes = _get_decrypted_pdf_bytes(reader)
    return pypdf.PdfReader(io.BytesIO(pdf_bytes)), pdf_bytes


class _Thumbnails:
    """Every page's thumbnail, from one open pdfium document.

    On a request thread they are drawn on a worker while the caller splits the
    pages: pdfium lets go of the interpreter, so the two overlap.  On the main
    thread they are drawn in turn.  That is the launch document, loaded while the
    window starts, and pdfium on another thread then crashed the app
    (tests/test_launch_document_native_safety.py).

    _NATIVE_LOCK is taken per page, and the PNG is written outside it, so a long
    document does not hold up another tab's page renders."""

    def __init__(self, pdf_bytes, n_pages):
        import pypdfium2 as pdfium
        from pdf.ocr_utils import _NATIVE_LOCK
        self._lock = _NATIVE_LOCK
        self._pool = None
        with self._lock:
            self._doc = pdfium.PdfDocument(pdf_bytes)
        if threading.current_thread() is not threading.main_thread():
            self._pool = ThreadPoolExecutor(1, thread_name_prefix='pw-thumbs')
            self._jobs = [self._pool.submit(self._draw, i) for i in range(n_pages)]

    def _draw(self, i):
        with self._lock:
            image = _thumbnail_image(self._doc, i)
        return _encode_thumbnail(image)

    def __getitem__(self, i):
        return self._jobs[i].result() if self._pool else self._draw(i)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        if self._pool:
            self._pool.shutdown(wait=True, cancel_futures=True)
        with self._lock:
            self._doc.close()


def _load_pages(session, reader, pdf_bytes, filename, progress_id=None):
    """Split an open, unprotected document into the session's page records, with
    its properties, form fields, links and bookmarks.  Returns the new records."""
    _cache_named_destinations(reader)   # else the per-page split below is O(links x dests)
    n_pages = len(reader.pages)
    _store_metadata(session, reader)
    form_fields = _form_utils.form_fields_of(reader)
    page_ids = {i: str(uuid.uuid4()) for i in range(n_pages)}
    _link_dests.mark_links(reader, page_ids)

    new_pages = []
    with _Thumbnails(pdf_bytes, n_pages) as thumbnails:
        for i in range(n_pages):
            if progress_id:
                set_progress(progress_id, i + 1, n_pages, 'progress.loading_page')
            w_pts, h_pts = _page_dimensions(reader, i)
            writer = pypdf.PdfWriter()
            writer.add_page(reader.pages[i])
            buf = io.BytesIO()
            writer.write(buf)
            page = {
                'id':          page_ids[i],
                'filename':    filename,
                'page_num':    i + 1,
                'total_pages': n_pages,
                'rotation':    0,
                'thumbnail':   thumbnails[i],
                'pdf_bytes':   buf.getvalue(),
                'form_fields': form_fields.get(i, []),
                'width_pts':   w_pts,
                'height_pts':  h_pts,
            }
            session['pages'].append(page)
            new_pages.append(page)

    try:
        session.setdefault('bookmarks', [])
        session['bookmarks'].extend(_read_outline_bookmarks(reader, page_ids))
    except Exception:
        pass
    return new_pages


def _preload_file(file_path, session_id, password=''):
    """Load a file into an existing, empty session: a double-click, a hand-off
    from a second instance, the bundled manual, or an unlock.

    Never raises: a session left without pages is the caller's sign of failure.
    Only a file that cannot be opened at all without a password sets
    session['needs_password'] and returns without pages; one that opens but
    forbids editing loads normally with session['restricted']."""
    session = sessions[session_id]
    try:
        pdf_bytes = _read_source(file_path)
        reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
        session['restricted'] = False
        if reader.is_encrypted:
            opened, restricted, is_open_password = _open_encrypted_reader(reader, password)
            if not opened:
                session['needs_password']      = True
                session['encrypted_file_path'] = file_path
                if password:
                    session['wrong_password']  = True
                return
            if is_open_password:
                session['password'] = password      # so saving protects it again
            session['restricted'] = restricted
            session.pop('needs_password', None)
            session.pop('wrong_password', None)
            # A restricted file keeps its path so the operator can still supply
            # the owner password later and unlock editing.
            if restricted:
                session['encrypted_file_path'] = file_path
            else:
                session.pop('encrypted_file_path', None)
            reader, pdf_bytes = _decrypted(pdf_bytes, password)
        _load_pages(session, reader, pdf_bytes, os.path.basename(file_path))
    except Exception as exc:
        logger.info(f'[preload] Failed to load {file_path}: {exc}')


def _ingest_document(session, src_path, safe_name, password='', progress_id=None):
    """Add one file already on disk at src_path to a session that may hold others.

    Shared by /api/upload (file saved to a temp path) and /api/open_paths (file
    opened by its real path via a native dialog).  Returns
    (new_pages:list, error:dict|None, pw_required:dict|None); the error is
    error_text.describe() plus the file it is about."""
    ext = os.path.splitext(safe_name.lower())[1]
    if ext != '.pdf' and ext not in NON_PDF_EXTENSIONS:
        return [], None, None

    try:
        pdf_bytes = _read_source(src_path)
    except Exception as exc:
        # Locked by another app, a cloud placeholder that could not be hydrated,
        # permissions, a dropped network share, a failed conversion.  Raising
        # would be a 500 the front end can only describe as a parse failure.
        logger.info(f'open: cannot read {src_path}: {exc}')
        return [], {'file': safe_name, **_error_text.describe(exc)}, None
    if ext != '.pdf':
        safe_name = os.path.splitext(safe_name)[0] + '.pdf'

    try:
        reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
    except Exception as parse_err:      # empty, cut short, or not a PDF at all
        logger.info(f'open: cannot parse {src_path}: {parse_err}')
        return [], {'file': safe_name, 'error': str(parse_err),
                    'error_key': 'err.unreadable_file'}, None
    if reader.is_encrypted:
        opened, restricted, is_open_password = _open_encrypted_reader(reader, password)
        if not opened:
            if password:
                return [], {'file': safe_name, 'error': 'Incorrect password',
                            'error_key': 'err.incorrect_password'}, None
            ref = str(uuid.uuid4())
            _encrypted_refs[ref] = {'path': src_path, 'filename': safe_name}
            return [], None, {'ref': ref, 'filename': safe_name}
        if is_open_password:
            session['password'] = password          # so saving protects it again
        if restricted:
            session['restricted']          = True
            session['encrypted_file_path'] = src_path
        reader, pdf_bytes = _decrypted(pdf_bytes, password)

    pages = _load_pages(session, reader, pdf_bytes, safe_name, progress_id)
    return [{k: v for k, v in p.items() if k != 'pdf_bytes'} for p in pages], None, None
