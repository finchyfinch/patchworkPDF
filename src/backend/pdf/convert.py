"""Turning text, Office and image files into PDF bytes before they are opened."""
from services import error_text as _error_text
import io
import logging
import os
import shutil
import sys
import tempfile
import threading

logger = logging.getLogger(__name__)


# ── Document conversion ───────────────────────────────────────────────────────
# Handled purely in Python — no office application needed
TEXT_EXTENSIONS   = {'.txt', '.csv'}

# Require an installed office application — converted via COM automation (Word/Excel)
OFFICE_EXTENSIONS = {'.doc', '.docx', '.odt', '.rtf', '.xls', '.xlsx', '.ods'}

# Raster images — converted to PDF pages with Pillow (one page per image frame,
# so multi-page TIFFs become multi-page PDFs).  All natively supported by Pillow.
IMAGE_EXTENSIONS  = {'.png', '.jpg', '.jpeg', '.gif', '.bmp',
                     '.tif', '.tiff', '.webp'}

# Every extension that is imported by converting it to PDF first.
NON_PDF_EXTENSIONS = (
    {'.txt', '.csv'} | OFFICE_EXTENSIONS | IMAGE_EXTENSIONS
)
MANUAL_CONVERT_MSG = (
    "No compatible office application was found to convert this file automatically. "
    "Please open it in your office application (Word, Excel, LibreOffice, etc.) "
    "and use File \u2192 Save As / Export to save it as a PDF first, "
    "then import that PDF into Patchwork PDF."
)


def _txt_to_pdf_bytes(src_path):
    """Convert a plain-text or CSV file to PDF bytes using reportlab."""
    from reportlab.pdfgen import canvas as _rlc
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm

    with open(src_path, 'r', encoding='utf-8', errors='replace') as f:
        lines = f.read().splitlines()

    buf     = io.BytesIO()
    pw, ph  = A4
    margin  = 20 * mm
    font_sz = 9
    line_h  = font_sz * 1.4

    # Wrap at the number of characters that actually fit the usable page width,
    # rather than a fixed 120 (which overflows the right margin — Courier's glyph
    # advance is 0.6 em, so 120 chars at 9pt is ~648pt, wider than A4's ~555pt
    # usable width).  Courier is monospaced, so char count maps directly to width.
    usable_w  = pw - 2 * margin
    char_adv  = font_sz * 0.6
    wrap_at   = max(16, int(usable_w / char_adv))

    c = _rlc.Canvas(buf, pagesize=A4)
    c.setFont('Courier', font_sz)
    y = ph - margin

    for line in lines:
        # Simple character wrap at the computed column width.
        while len(line) > wrap_at:
            c.drawString(margin, y, line[:wrap_at])
            y -= line_h
            line = '    ' + line[wrap_at:]
            if y < margin:
                c.showPage()
                c.setFont('Courier', font_sz)
                y = ph - margin
        c.drawString(margin, y, line)
        y -= line_h
        if y < margin:
            c.showPage()
            c.setFont('Courier', font_sz)
            y = ph - margin

    c.save()
    buf.seek(0)
    return buf.read()


# msoAutomationSecurityForceDisable.  Office started by a program defaults to
# running every macro in the file it opens, without asking — so opening somebody's
# document here would have run its code.  Set before every Open; if it cannot be
# set, the conversion fails rather than carrying on.
_MACROS_OFF = 3


def _office_to_pdf_via_com(src_path):
    """Convert a Word or Excel file to PDF by driving the installed Office app via COM.

    Each conversion runs in a dedicated thread with its own CoInitialize/CoUninitialize
    so that consecutive Word→Excel (or any mixed) conversions don't conflict.
    Works with all Office versions including Microsoft 365 Click-to-Run.
    DispatchEx starts a private copy of the app: Dispatch could hand back the one
    the user is working in, and Quit() then closed their documents.
    Windows-only — callers fall back to LibreOffice elsewhere.
    """
    if sys.platform != 'win32':
        raise _error_text.UserError('err.convert_manually', MANUAL_CONVERT_MSG)

    try:
        import win32com.client as _wc
        import pythoncom as _pc
    except ImportError:
        raise _error_text.UserError('err.convert_manually', MANUAL_CONVERT_MSG)

    ext      = os.path.splitext(src_path)[1].lower()
    out_dir  = tempfile.mkdtemp()
    out_path = os.path.join(out_dir, 'converted.pdf')
    abs_src  = os.path.abspath(src_path)
    abs_out  = os.path.abspath(out_path)

    # Result carrier for the worker thread
    result = {'bytes': None, 'error': None}

    def _worker():
        _pc.CoInitialize()
        try:
            if ext in {'.doc', '.docx', '.odt', '.rtf'}:
                app = _wc.DispatchEx('Word.Application')
                try:
                    app.Visible = False
                    app.DisplayAlerts = 0
                    app.AutomationSecurity = _MACROS_OFF
                    doc = app.Documents.Open(abs_src, ConfirmConversions=False,
                                             ReadOnly=True, AddToRecentFiles=False)
                    doc.SaveAs(abs_out, FileFormat=17)  # 17 = wdFormatPDF
                    doc.Close(False)
                finally:
                    app.Quit()

            elif ext in {'.xls', '.xlsx', '.ods'}:
                app = _wc.DispatchEx('Excel.Application')
                try:
                    app.Visible = False
                    app.DisplayAlerts = False
                    app.AutomationSecurity = _MACROS_OFF
                    wb = app.Workbooks.Open(abs_src, UpdateLinks=0, ReadOnly=True)
                    # ExportAsFixedFormat(xlTypePDF=0, filename, xlQualityStandard=0,
                    #   IncludeDocProperties=True, IgnorePrintAreas=False,
                    #   OpenAfterPublish=False)
                    wb.ExportAsFixedFormat(0, abs_out, 0, True, False)
                    wb.Close(False)
                finally:
                    app.Quit()

            else:
                result['error'] = MANUAL_CONVERT_MSG
                return

            if not os.path.isfile(abs_out):
                result['error'] = MANUAL_CONVERT_MSG
                return

            with open(abs_out, 'rb') as f:
                result['bytes'] = f.read()

        except Exception as e:
            result['error'] = MANUAL_CONVERT_MSG
            logger.info(f'[COM conversion] {type(e).__name__}: {e}')
        finally:
            _pc.CoUninitialize()
            shutil.rmtree(out_dir, ignore_errors=True)

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    t.join(timeout=120)   # 2-minute ceiling per file

    if t.is_alive():
        raise RuntimeError('Office conversion timed out. Please convert the file to PDF manually.')

    if result['error']:
        raise RuntimeError(result['error'])

    if result['bytes'] is None:
        raise _error_text.UserError('err.convert_manually', MANUAL_CONVERT_MSG)

    return result['bytes']


def _find_soffice():
    """Locate the LibreOffice (or OpenOffice) headless binary, or None.

    Checks PATH first, then the usual per-platform install locations."""
    import shutil as _shutil
    for name in ('soffice', 'libreoffice'):
        found = _shutil.which(name)
        if found:
            return found

    candidates = []
    if sys.platform == 'win32':
        for base in (os.environ.get('PROGRAMFILES', r'C:\Program Files'),
                     os.environ.get('PROGRAMFILES(X86)', r'C:\Program Files (x86)')):
            if base:
                candidates.append(os.path.join(base, 'LibreOffice', 'program', 'soffice.exe'))
    elif sys.platform == 'darwin':
        candidates.append('/Applications/LibreOffice.app/Contents/MacOS/soffice')
    else:  # Linux / other Unix
        candidates += [
            '/usr/bin/soffice', '/usr/local/bin/soffice',
            '/opt/libreoffice/program/soffice', '/snap/bin/libreoffice',
        ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def _libreoffice_host_binary():
    """Under Flatpak the sandbox cannot see host binaries, so probe the HOST for
    LibreOffice via ``flatpak-spawn --host``.  Returns the host command name
    ('soffice' or 'libreoffice') or None.  Requires the Flatpak to hold the
    ``--talk-name=org.freedesktop.Flatpak`` permission."""
    import subprocess as _subprocess
    for name in ('soffice', 'libreoffice'):
        try:
            r = _subprocess.run(
                ['flatpak-spawn', '--host', 'sh', '-c', f'command -v {name}'],
                capture_output=True, timeout=10)
            if r.returncode == 0 and r.stdout.strip():
                return name
        except Exception:
            return None
    return None


def _office_to_pdf_via_libreoffice(src_path):
    """Convert a Word/Excel/ODF file to PDF using a headless LibreOffice process.

    Cross-platform, and the only office converter available on macOS/Linux.
    Requires LibreOffice (or OpenOffice) to be installed.  Under Flatpak the
    host's LibreOffice is driven via ``flatpak-spawn --host``; because the host
    and sandbox do not share ``/tmp``, the work files are staged under the real
    home directory (bind-mounted at the same absolute path in both) instead."""
    import subprocess as _subprocess
    import shutil as _shutil
    import pathlib as _pathlib
    from platform_io import platform_paths as _pp

    flatpak = _pp.is_flatpak()
    if flatpak:
        soffice = _libreoffice_host_binary()
        if not soffice:
            raise _error_text.UserError('err.convert_manually', MANUAL_CONVERT_MSG)
        cmd_prefix = ['flatpak-spawn', '--host']
        # A location visible at the SAME absolute path from both the sandbox and
        # the host (the real home is bind-mounted at /home/<user>), unlike the
        # sandbox-private /tmp that tempfile.mkdtemp() would otherwise use.
        shared = os.path.expanduser('~/.cache')
        os.makedirs(shared, exist_ok=True)
        out_dir     = tempfile.mkdtemp(dir=shared)
        profile_dir = tempfile.mkdtemp(dir=shared)
        # The source may live in the sandbox-private temp area; stage a copy in
        # the shared dir so the host LibreOffice process can read it.
        src_arg = os.path.join(out_dir, 'source' + os.path.splitext(src_path)[1])
        _shutil.copyfile(src_path, src_arg)
    else:
        soffice = _find_soffice()
        if not soffice:
            raise _error_text.UserError('err.convert_manually', MANUAL_CONVERT_MSG)
        cmd_prefix = []
        out_dir     = tempfile.mkdtemp()
        profile_dir = tempfile.mkdtemp()
        src_arg     = os.path.abspath(src_path)

    # Suppress the console-window flash on Windows.
    creationflags = getattr(_subprocess, 'CREATE_NO_WINDOW', 0) if sys.platform == 'win32' else 0
    try:
        cmd = cmd_prefix + [
            soffice, '--headless', '--norestore', '--nolockcheck', '--nodefault',
            f'-env:UserInstallation={_pathlib.Path(profile_dir).as_uri()}',
            '--convert-to', 'pdf', '--outdir', out_dir, src_arg,
        ]
        proc = _subprocess.run(cmd, capture_output=True, timeout=120,
                               creationflags=creationflags)
        # LibreOffice writes "<stem>.pdf" into out_dir; pick whatever PDF it made
        # (out_dir is fresh) rather than guessing the exact sanitised name.
        produced = [f for f in os.listdir(out_dir) if f.lower().endswith('.pdf')]
        if not produced:
            stderr = (proc.stderr or b'').decode('utf-8', 'replace').strip()
            raise RuntimeError(
                f'LibreOffice produced no PDF (rc={proc.returncode}). {stderr}'.strip())
        with open(os.path.join(out_dir, produced[0]), 'rb') as f:
            return f.read()
    except _subprocess.TimeoutExpired:
        raise RuntimeError('LibreOffice conversion timed out. '
                           'Please convert the file to PDF manually.')
    finally:
        _shutil.rmtree(out_dir, ignore_errors=True)
        _shutil.rmtree(profile_dir, ignore_errors=True)


# Office conversion is NOT re-entrant.  Word and Excel are single-instance COM
# servers per user session: two threads that Dispatch('Word.Application') get the
# SAME application object, so the first one to finish calls app.Quit() and rips
# the server out from under the other, which then fails with an RPC error and is
# reported to the user as MANUAL_CONVERT_MSG ("no compatible office
# application") even though Word is installed and fine.  LibreOffice has the
# same shape of problem via its profile lock.  Serialise every conversion.
_OFFICE_LOCK = threading.Lock()


def _office_to_pdf_bytes(src_path):
    """Convert a Word/Excel/ODF file to PDF.

    On Windows, prefer the installed Office app via COM (best fidelity); if that
    is unavailable or fails, fall back to LibreOffice.  On macOS/Linux, LibreOffice
    is the only option.  Raises UserError(MANUAL_CONVERT_MSG) if no converter
    succeeds.

    Serialised on _OFFICE_LOCK — concurrent conversions corrupt each other (see
    the note above)."""
    with _OFFICE_LOCK:
        return _office_to_pdf_bytes_locked(src_path)


def _office_to_pdf_bytes_locked(src_path):
    if sys.platform == 'win32':
        try:
            return _office_to_pdf_via_com(src_path)
        except Exception as com_err:
            logger.info(f'[office] COM conversion unavailable/failed ({com_err}); '
                 f'trying LibreOffice')
    try:
        return _office_to_pdf_via_libreoffice(src_path)
    except Exception as lo_err:
        logger.info(f'[office] LibreOffice conversion failed: {lo_err}')
        raise _error_text.UserError('err.convert_manually', MANUAL_CONVERT_MSG)


def _flatten_image(im):
    """Return an RGB copy of a PIL image, compositing any transparency onto a
    white background so it renders correctly on an opaque PDF page."""
    from PIL import Image as _PImage
    if im.mode in ('RGBA', 'LA') or (im.mode == 'P' and 'transparency' in im.info):
        rgba = im.convert('RGBA')
        bg   = _PImage.new('RGB', rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[-1])
        return bg
    if im.mode != 'RGB':
        return im.convert('RGB')
    return im.copy()


def _image_to_pdf_bytes(src_path):
    """Convert an image file to PDF bytes — one page per image frame (so a
    multi-page TIFF becomes a multi-page PDF).  Each page takes the image's own
    aspect ratio, scaled to fit within an A4 envelope, with the image full-bleed
    (no margins)."""
    from reportlab.pdfgen import canvas as _rlc
    from reportlab.lib.utils import ImageReader
    from reportlab.lib.pagesizes import A4
    from PIL import Image as _PImage, ImageSequence as _ImageSequence

    max_w, max_h = A4   # 595.27 × 841.89 pt
    buf    = io.BytesIO()
    c      = _rlc.Canvas(buf)
    frames = 0

    with _PImage.open(src_path) as im:
        for frame in _ImageSequence.Iterator(im):
            rgb    = _flatten_image(frame)
            iw, ih = rgb.size
            if iw <= 0 or ih <= 0:
                continue
            ar = iw / ih
            if ar >= (max_w / max_h):      # wide → constrain by width
                pw, ph = max_w, max_w / ar
            else:                          # tall → constrain by height
                pw, ph = max_h * ar, max_h
            c.setPageSize((pw, ph))
            c.drawImage(ImageReader(rgb), 0, 0, width=pw, height=ph)
            c.showPage()
            frames += 1

    if not frames:
        raise _error_text.UserError('err.unreadable_file',
                                     'The image file contained no readable image data.')

    c.save()
    buf.seek(0)
    return buf.read()


def _convert_to_pdf_bytes(src_path):
    """Dispatch to the right converter based on file extension."""
    ext = os.path.splitext(src_path)[1].lower()
    if ext in TEXT_EXTENSIONS:
        return _txt_to_pdf_bytes(src_path)
    if ext in OFFICE_EXTENSIONS:
        return _office_to_pdf_bytes(src_path)
    if ext in IMAGE_EXTENSIONS:
        return _image_to_pdf_bytes(src_path)
    raise _error_text.UserError('err.convert_manually', MANUAL_CONVERT_MSG)
