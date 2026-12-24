"""Writing a document: assembling the pages, shrinking, protecting, and putting
the file on disk without risking the old one."""
from services import error_text as _error_text
import errno
import gc
import io
import logging
import os
import pypdf
import shutil
import uuid
from contextlib import contextmanager
from pdf import form_utils as _form_utils
from pdf import link_dests as _link_dests
from pdf.doc_info import _apply_metadata, _write_outlines

logger = logging.getLogger(__name__)


def _encrypt_pdf_bytes(pdf_bytes, password):
    """Apply AES-256 encryption (revision 6, the PDF 2.0 one) to written PDF bytes.

    Revision 5 was Adobe's interim form: its password check is a single hash, so
    guessing is far cheaper.  Files saved with it still open, and the next save
    upgrades them.

    Raises when it cannot.  It used to fall back to weak RC4 and then to the
    UNENCRYPTED bytes, and the app reported a normal save: a document the user
    believes is protected must fail loudly instead."""
    if not password:
        return pdf_bytes
    try:
        # Cloned, not appended: append() leaves the document properties behind.
        writer = pypdf.PdfWriter(clone_from=pypdf.PdfReader(io.BytesIO(pdf_bytes)))
        writer.encrypt(user_password=password, owner_password=password,
                       algorithm='AES-256')     # pypdf's name for R6
        buf = io.BytesIO()
        writer.write(buf)
        out = buf.getvalue()
        if not pypdf.PdfReader(io.BytesIO(out)).is_encrypted:
            raise RuntimeError('the result is not encrypted')
        return out
    except Exception as exc:
        logger.exception('[encrypt] could not protect the document')
        raise _error_text.UserError('err.password_not_applied',
                                     f'could not apply the password ({exc})') from exc


def _resolve_save_pages(session, page_ids):
    """Return the list of session pages to write, in layout order.

    When page_ids is provided (a subset selected in the Layout view) only those
    pages are kept — letting the user save any combination of pages. The order
    always follows the current layout, never the order ids arrive in.
    Returns None when page_ids names no existing pages."""
    if not page_ids:
        return session['pages']
    wanted = set(page_ids)
    subset = [p for p in session['pages'] if p['id'] in wanted]
    return subset or None


def _build_merged_pdf(session, pages_to_save, include_outlines=True):
    """The file Save writes: the assembled pages, protected if the session is."""
    return _encrypt_pdf_bytes(
        _assemble_pdf(session, pages_to_save, include_outlines),
        session.get('password', ''))


def _assemble_pdf(session, pages_to_save, include_outlines=True, optimise=True):
    """Merge the given session pages into one UNENCRYPTED PDF; return the bytes.

    Print uses this too (optimise=False: nobody keeps that file, so don't spend
    seconds shrinking it), which is what puts filled form values on paper.

    Each page is added as-is (its original PDF page object), so the page
    structure — text, vectors, form fields — is preserved, never flattened to an
    image. Outlines/bookmarks are written only for full-document saves: their
    page indices are resolved against the full session, so they don't line up
    with a selected subset and are skipped there."""
    with _collector_paused():
        return _assembled(session, pages_to_save, include_outlines, optimise)


@contextmanager
def _collector_paused():
    """Hold off the cyclic garbage collector.  Assembling makes a great many
    small objects that all stay alive to the end, and re-scanning them took a
    quarter of a save.  Overlapping saves each restore what they found, so the
    collector is always on again once the last one is done."""
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


def _assembled(session, pages_to_save, include_outlines, optimise):
    writer = pypdf.PdfWriter()
    for page in pages_to_save:
        reader = pypdf.PdfReader(io.BytesIO(page['pdf_bytes']))
        writer.add_page(reader.pages[0])
    # Before the dedupe, which may renumber the pages the links point at.
    _link_dests.restore_links(writer, [p['id'] for p in pages_to_save])

    # Deduplicating objects is a size optimisation, never a requirement.  It has
    # to decode every stream to hash it, which fails on images whose filter needs
    # an external binary we may not ship (e.g. JBIG2 needs jbig2dec).  A document
    # we cannot shrink must still save, so treat any failure here as "skip it".
    #
    # ONE pass is not enough.  Each page was split into its own PDF, so a shared
    # image with a soft mask arrives as N copies of the image AND N copies of the
    # mask: the first pass merges the masks, and only then do the N images (which
    # pointed at different masks) become identical.  A single pass left 3 MB of
    # byte-identical images in a 9 MB manual — saving grew it by 37%.  Repeat
    # until the object count stops falling (two or three passes in practice).
    try:
        if optimise:
            _dedupe_until_stable(writer)
    except Exception as exc:
        logger.info(f'[save] object compression skipped ({exc.__class__.__name__}: {exc})')

    _apply_metadata(writer, session)
    if include_outlines:
        _write_outlines(writer, session)

    out_buf = io.BytesIO()
    writer.write(out_buf)
    merged_bytes = _form_utils.build_acroform_on_save(out_buf.getvalue(), pages_to_save)
    return _pack_object_streams(merged_bytes) if optimise else merged_bytes


_DEDUPE_MAX_PASSES = 6


def _dedupe_until_stable(writer):
    """Run pypdf's identical-object merge until it stops removing objects."""
    def live():
        objs = getattr(writer, '_objects', None)
        return None if objs is None else sum(1 for o in objs if o is not None)
    before = live()
    for i in range(_DEDUPE_MAX_PASSES):
        writer.compress_identical_objects(remove_duplicates=True, remove_unreferenced=True)
        after = live()
        if before is None or after is None or after >= before:
            break
        before = after


def _pack_object_streams(pdf_bytes):
    """Lossless repack: put the small objects (page dicts, fonts' descriptors,
    annotations) into compressed object streams.  Saves 5-20% on documents with
    many pages or drawings (a 93-page wiring set: 9.3 -> 8.3 MB).  Streams are
    not re-encoded.  Best effort: any failure returns the input unchanged."""
    try:
        import pikepdf
        from pdf.ocr_utils import _NATIVE_LOCK
        with _NATIVE_LOCK:
            with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
                buf = io.BytesIO()
                pdf.save(buf, compress_streams=True, recompress_flate=False,
                         object_stream_mode=pikepdf.ObjectStreamMode.generate)
        out = buf.getvalue()
        return out if len(out) < len(pdf_bytes) else pdf_bytes
    except Exception as exc:
        logger.info(f'[save] object-stream packing skipped ({exc.__class__.__name__}: {exc})')
        return pdf_bytes


def _write_file_atomic(path, data):
    """Write *data* to *path* so that a failure leaves any existing file intact.

    The bytes go to a temporary file in the same folder, reach the disk, and only
    then replace the target.  Opening the target for writing first, as Save used
    to, empties it before a byte is written: a full disk or a dropped network
    share destroyed the user's original."""
    target = os.path.realpath(path) if os.path.islink(path) else path
    exists = os.path.exists(target)
    if exists and not os.access(target, os.W_OK):
        raise PermissionError(errno.EACCES, 'The file is read-only', target)
    tmp = os.path.join(os.path.dirname(target), f'.pw-{uuid.uuid4().hex[:12]}.tmp')
    try:
        with open(tmp, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if exists:
            try:
                shutil.copymode(target, tmp)
            except OSError:
                pass
        os.replace(tmp, target)
        return
    except PermissionError:
        # The folder takes no new files, or another program holds the target in a
        # way that allows writing but not replacing.  Only then write in place.
        if not exists:
            raise
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    with open(target, 'rb') as f:
        original = f.read()
    try:
        with open(target, 'r+b') as f:      # r+b: opening must not empty it
            f.write(data)
            f.truncate()
            f.flush()
            os.fsync(f.fileno())
    except Exception:
        try:
            with open(target, 'r+b') as f:
                f.write(original)
                f.truncate()
        except OSError:
            logger.exception(f'[save] could not put the original back: {target}')
        raise
