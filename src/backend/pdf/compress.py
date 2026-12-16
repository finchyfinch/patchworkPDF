"""compress.py — Layout's Compress: make a PDF smaller by re-working its pictures.

Text, fonts and vector drawings are never touched, so pages stay sharp and
searchable.  Lossless savings (object streams, duplicate resources) happen on
every Save in pdf_core._build_merged_pdf; this module is the LOSSY part.

How a picture is treated (v3.6 rework — the old per-page code is gone):

  * Resolution is judged by how big the picture is DRAWN on the page (its
    placement, read from the content stream with the current transformation
    matrix), not by the page size.  A 600-dpi photo shown in a 2-inch box is
    downsampled; the old code compared it with the whole page and kept it.
  * Photos become JPEG at the preset's quality.  A JPEG that needs no
    downsampling is re-encoded only if it was saved at a clearly higher quality
    than the preset (estimated from its quantisation tables) — otherwise it is
    left alone, because re-encoding only adds artefacts.
  * Screenshots, diagrams and other flat-colour pictures stay LOSSLESS (JPEG
    smears their edges and text); they are only downsampled when far above the
    target.  Colour pictures that are really grey are stored as grey.
  * CMYK JPEGs with an Adobe marker store their values INVERTED.  pdfium
    inverts them; pikepdf/Pillow do not, and the old code turned such pictures
    into solid black boxes (page_10_image_issue.pdf).  `_decode_jpeg` inverts.
  * ASCII85/ASCIIHex wrappers around a JPEG (+25% for nothing) are removed.
  * Optional black & white mode for SCANS: a picture covering most of the page
    becomes a 1-bit CCITT G4 image — tiny, crisp text, colour lost.
  * Pictures with transparency keep their mask; colour-key masks, stencils,
    palettes, 16-bit, JPEG 2000, JBIG2/CCITT and exotic colour spaces are left
    as they are.

Every rewritten page is CHECKED: old and new are rendered small and compared
block by block; a page where any region changed drastically keeps its original
bytes (`[compress] verify` in the log).  Compression must never destroy content.

Concurrency: pikepdf and pdfium work holds `_NATIVE_LOCK` (see CLAUDE.md);
decoding, resizing and encoding run in a thread pool outside it — Pillow
releases the GIL, measured ~3x on 4+ cores.  Identical pictures (a logo on
every page) are processed once.
"""

import hashlib
import io
import logging
import math
import os
import time
import zlib
from concurrent.futures import ThreadPoolExecutor

logger = logging.getLogger(__name__)

# Presets the dialog offers.  dpi = target resolution of pictures as drawn on
# the page; quality = JPEG quality for photos.
PRESETS = {
    'email':  {'dpi': 100, 'quality': 50},
    'screen': {'dpi': 150, 'quality': 65},
    'print':  {'dpi': 225, 'quality': 80},
}

_DOWNSAMPLE_ABOVE = 1.25   # downsample photos only above 1.25 x target dpi
_GRAPHIC_ABOVE    = 2.0    # flat graphics only above 2 x target (keeps edges)
_REENCODE_MARGIN  = 8      # re-encode a JPEG only if its quality > preset + 8
_MIN_GAIN         = 0.90   # a new encoding must be <= 90% of the old to be used
_BW_COVER         = 0.60   # "scan": one picture covering >= 60% of the page
_BW_TEXT_FRACTION = 0.90   # share of near-black/near-white pixels for B&W
_BW_MAX_DPI       = 300    # B&W scans are kept at up to 300 dpi (crisp text)
_VERIFY_SCALE     = 0.5    # verification render: 36 dpi
_VERIFY_BLOCK     = 8      # px blocks compared after the render
_VERIFY_LIMIT     = 110    # grey levels: a block changing more than this fails
_VERIFY_LIMIT_BW  = 170    # looser for B&W (mid-greys legitimately go white)
_FORM_DEPTH       = 6
_PALETTE_REDUCE_BELOW = 75   # presets under this JPEG quality may cut graphics to 256 colours
_MIN_PAGE_IMAGE_BYTES = 24 * 1024   # skip pages with less picture data

_GENERALIZED = ('/ASCII85Decode', '/ASCIIHexDecode', '/A85', '/AHx')
_SKIP_FILTERS = ('/JPXDecode', '/JBIG2Decode', '/CCITTFaxDecode')

# IJG standard luminance quantisation table (quality 50), zig-zag independent
# for our purpose (we compare means).
_STD_LUMA = [16, 11, 10, 16, 24, 40, 51, 61, 12, 12, 14, 19, 26, 58, 60, 55,
             14, 13, 16, 24, 40, 57, 69, 56, 14, 17, 22, 29, 51, 87, 80, 62,
             18, 22, 37, 56, 68, 109, 103, 77, 24, 35, 55, 64, 81, 104, 113, 92,
             49, 64, 78, 87, 103, 121, 120, 101, 72, 92, 95, 98, 112, 100, 103, 99]


def settings_for(preset=None, dpi=None, quality=None, bw=False):
    """Normalise the dialog's choice into {'dpi', 'quality', 'bw'}."""
    base = dict(PRESETS.get(preset or 'screen', PRESETS['screen']))
    if dpi is not None:
        base['dpi'] = max(50, min(400, int(dpi)))
    if quality is not None:
        base['quality'] = max(10, min(95, int(quality)))
    base['bw'] = bool(bw)
    return base


# ── Reading the page: where is each picture drawn, and how big? ───────────────
def _mat_mul(m, n):
    a, b, c, d, e, f = m
    A, B, C, D, E, F = n
    return (a * A + b * C, a * B + b * D, c * A + d * C, c * B + d * D,
            e * A + f * C + E, e * B + f * D + F)


def _collect_images(pikepdf, page_obj):
    """Read where the page draws its pictures.

    Returns (found, unused): `found` maps objgen -> {'obj', 'w_pt', 'h_pt'}
    for every image XObject the page draws (inside form XObjects too) with the
    LARGEST size it is drawn at; `unused` lists the names in the page's own
    /XObject dictionary that nothing on the page draws.

    Why `unused` matters: a document whose pages share ONE resource dictionary
    gives every page, once split, a reference to every picture in the file.
    Save dedupes them, so nobody noticed — until Compress shrank a picture on
    the page that draws it while the page that merely LISTS it kept the
    original, and the saved file stored both (6.4 MB SAT procedure: 2.5 MB
    instead of 1.2).  Unused entries are dropped; `unused` is None whenever
    that would not be safe (a content stream that would not parse, a Type 3
    font that borrows the page's resources)."""
    found = {}
    used_page_names = set()
    state = {'ok': True}

    def visit(container, resources, ctm, depth, page_level):
        if depth > _FORM_DEPTH:
            state['ok'] = False
            return
        try:
            ops = pikepdf.parse_content_stream(container, 'q Q cm Do')
        except Exception:
            state['ok'] = False
            return
        xobjs = resources.get('/XObject') if resources is not None else None
        stack = []
        cur = ctm
        for operands, op in ops:
            o = str(op)
            if o == 'q':
                stack.append(cur)
            elif o == 'Q':
                if stack:
                    cur = stack.pop()
            elif o == 'cm' and len(operands) == 6:
                try:
                    cur = _mat_mul(tuple(float(v) for v in operands), cur)
                except Exception:
                    pass
            elif o == 'Do' and operands and xobjs is not None:
                name = operands[0]
                if page_level:
                    used_page_names.add(str(name))
                try:
                    x = xobjs.get(name)
                except Exception:
                    x = None
                if x is None:
                    continue
                st = x.get('/Subtype')
                if st == '/Image':
                    w = math.hypot(cur[0], cur[1])
                    h = math.hypot(cur[2], cur[3])
                    rec = found.get(x.objgen)
                    if rec is None:
                        found[x.objgen] = {'obj': x, 'w_pt': w, 'h_pt': h}
                    else:
                        rec['w_pt'] = max(rec['w_pt'] or 0, w)
                        rec['h_pt'] = max(rec['h_pt'] or 0, h)
                elif st == '/Form':
                    m = x.get('/Matrix')
                    try:
                        fm = tuple(float(v) for v in m) if m is not None else (1, 0, 0, 1, 0, 0)
                    except Exception:
                        fm = (1, 0, 0, 1, 0, 0)
                    own = x.get('/Resources')
                    visit(x, own if own is not None else resources, _mat_mul(fm, cur),
                          depth + 1, page_level and own is None)

    page_res = page_obj.obj.get('/Resources')
    visit(page_obj, page_res, (1, 0, 0, 1, 0, 0), 0, True)

    unused = None
    if state['ok'] and page_res is not None:
        try:
            fonts = page_res.get('/Font') or {}
            borrow = any(f.get('/Subtype') == '/Type3' and f.get('/Resources') is None
                         for f in fonts.values())
            xobjs = page_res.get('/XObject')
            if not borrow and xobjs is not None:
                unused = [k for k in xobjs.keys() if k not in used_page_names]
        except Exception:
            unused = None
    return found, unused


def _filters(obj):
    import pikepdf
    f = obj.get('/Filter')
    if f is None:
        return []
    if isinstance(f, pikepdf.Array):
        return [str(x) for x in f]
    return [str(f)]


def _peel(data, wrappers):
    """Undo lossless wrapper filters, in order.  None if one is not supported."""
    import base64
    import binascii
    for f in wrappers:
        try:
            if f in ('/ASCII85Decode', '/A85'):
                t = data.strip()
                if t.startswith(b'<~'):
                    t = t[2:]
                if not t.endswith(b'~>'):
                    t = t + b'~>'
                data = base64.a85decode(b'<~' + t, adobe=True, ignorechars=b' \t\n\r\x0b\x0c')
            elif f in ('/ASCIIHexDecode', '/AHx'):
                t = bytes(c for c in data if c not in b' \t\n\r\x0b\x0c').rstrip(b'>')
                if len(t) % 2:
                    t += b'0'
                data = binascii.unhexlify(t)
            elif f in ('/FlateDecode', '/Fl'):
                data = zlib.decompress(data)
            else:
                return None
        except Exception:
            return None
    return data


def _colorspace(pikepdf, obj):
    """('gray'|'rgb'|'cmyk', icc_array_or_None) or (None, None) if unsupported."""
    cs = obj.get('/ColorSpace')
    if cs is None:
        return None, None
    if isinstance(cs, pikepdf.Name):
        return {'/DeviceGray': ('gray', None), '/DeviceRGB': ('rgb', None),
                '/DeviceCMYK': ('cmyk', None), '/CalGray': ('gray', None),
                '/CalRGB': ('rgb', None)}.get(str(cs), (None, None))
    try:
        kind = str(cs[0])
    except Exception:
        return None, None
    if kind == '/ICCBased':
        try:
            n = int(cs[1].get('/N'))
        except Exception:
            return None, None
        return {1: 'gray', 3: 'rgb', 4: 'cmyk'}.get(n), cs
    if kind in ('/Indexed', '/I'):
        try:
            base = cs[1]
            bname = str(base[0]) if isinstance(base, pikepdf.Array) else str(base)
        except Exception:
            return None, None
        if bname in ('/DeviceRGB', '/DeviceGray', '/ICCBased', '/CalRGB', '/CalGray'):
            return 'indexed', None
        return None, None
    if kind in ('/CalRGB',):
        return 'rgb', None
    if kind in ('/CalGray',):
        return 'gray', None
    return None, None          # Indexed, Lab, Separation, DeviceN, Pattern


def _decode_inverting(obj, ncomp):
    d = obj.get('/Decode')
    if d is None:
        return False, True     # (inverted, default)
    try:
        vals = [float(v) for v in d]
    except Exception:
        return False, False
    if vals == [0.0, 1.0] * ncomp:
        return False, True
    if vals == [1.0, 0.0] * ncomp:
        return True, True
    return False, False        # unusual mapping: leave the image alone


# ── Jobs ──────────────────────────────────────────────────────────────────────
class _Job:
    """One distinct picture (by content), with everything phase 2 needs and no
    pikepdf objects (those stay under the lock)."""
    __slots__ = ('key', 'kind', 'jpeg', 'pil', 'width', 'height', 'space', 'icc_ok',
                 'decode_inv', 'w_pt', 'h_pt', 'page_w_pt', 'page_h_pt', 'cover',
                 'old_len', 'has_smask', 'strip_only', 'icc')

    def __init__(self):
        self.jpeg = None
        self.pil = None
        self.w_pt = None
        self.h_pt = None
        self.cover = 0.0
        self.strip_only = False
        self.icc = None


def _job_for(pikepdf, obj, rec, page_w, page_h):
    """Build a _Job for an image XObject, or None to leave it alone."""
    if obj.get('/ImageMask') or '/Mask' in obj:
        return None
    try:
        bpc = int(obj.get('/BitsPerComponent', 8) or 8)
    except Exception:
        return None
    if bpc != 8:
        return None
    smask = obj.get('/SMask')
    if smask is not None and smask.get('/Matte') is not None:
        return None                       # pre-multiplied: needs the exact pixels
    space, icc = _colorspace(pikepdf, obj)
    if space is None:
        return None
    ncomp = {'gray': 1, 'rgb': 3, 'cmyk': 4, 'indexed': 1}[space]
    inv, ok = _decode_inverting(obj, ncomp)
    if not ok:
        return None
    filts = _filters(obj)
    if any(f in _SKIP_FILTERS for f in filts):
        return None
    try:
        raw = obj.read_raw_bytes()
    except Exception:
        return None
    job = _Job()
    job.width, job.height = int(obj.get('/Width')), int(obj.get('/Height'))
    job.space, job.decode_inv = space, inv
    job.icc_ok = icc is not None
    if space == 'cmyk' and icc is not None:
        try:
            job.icc = bytes(icc[1].read_bytes())
        except Exception:
            job.icc = None
    job.has_smask = smask is not None
    job.old_len = len(raw)
    job.w_pt, job.h_pt = rec.get('w_pt'), rec.get('h_pt')
    job.page_w_pt, job.page_h_pt = page_w, page_h
    if job.w_pt and job.h_pt and page_w and page_h:
        job.cover = (job.w_pt * job.h_pt) / (page_w * page_h)
    if filts and filts[-1] == '/DCTDecode':
        # Peel ASCII85/Hex/Flate wrappers off the JPEG (pikepdf will not hand
        # back a stream that still ends in a lossy filter).
        job.jpeg = _peel(raw, filts[:-1])
        if job.jpeg is None:
            return None
        job.kind = 'jpeg'
        job.strip_only = len(filts) > 1
    elif all(f in ('/FlateDecode', '/Fl', '/LZWDecode', '/LZW', '/RunLengthDecode', '/RL')
             or f in _GENERALIZED for f in filts):
        try:
            job.pil = pikepdf.PdfImage(obj).as_pil_image()
        except Exception:
            return None
        if space == 'indexed':
            if inv:
                return None
            job.pil = job.pil.convert('RGB')
        elif inv:
            from PIL import ImageChops
            job.pil = ImageChops.invert(job.pil)
        job.kind = 'lossless'
    else:
        return None
    job.key = _image_key(pikepdf, obj, raw)
    return job if job.key is not None else None


def _image_key(pikepdf, obj, raw=None):
    """Content identity of an image XObject: equal keys = the same picture."""
    try:
        if raw is None:
            raw = obj.read_raw_bytes()
        space, _icc = _colorspace(pikepdf, obj)
        h = hashlib.sha1(raw)
        h.update(f"{obj.get('/Width')}x{obj.get('/Height')}{space}"
                 f"{obj.get('/Decode')}{obj.get('/SMask') is not None}{_filters(obj)}".encode())
        return h.hexdigest()
    except Exception:
        return None


# ── Phase 2: pixels (no pikepdf, no lock) ─────────────────────────────────────
def estimate_jpeg_quality(pil):
    """IJG-style quality (1-100) from a JPEG's luminance table; None if unknown."""
    try:
        q = pil.quantization
        t = q.get(0) if q else None
        if not t:
            return None
        scale = 100.0 * (sum(t) / len(t)) / (sum(_STD_LUMA) / len(_STD_LUMA))
        if scale <= 0:
            return 100
        quality = (200.0 - scale) / 2.0 if scale <= 100 else 5000.0 / scale
        return max(1, min(100, round(quality)))
    except Exception:
        return None


def _decode_jpeg(job, draft_to=None):
    from PIL import Image, ImageChops
    im = Image.open(io.BytesIO(job.jpeg))
    est = estimate_jpeg_quality(im)
    if draft_to and im.mode in ('RGB', 'L', 'CMYK'):
        try:
            im.draft(im.mode, draft_to)    # DCT-domain downscale: fast
        except Exception:
            pass
    im.load()
    if im.mode == 'CMYK':
        adobe = 'adobe' in im.info
        if adobe != job.decode_inv:        # Adobe CMYK is stored inverted
            im = ImageChops.invert(im)
    elif job.decode_inv:
        im = ImageChops.invert(im)
    return im, est


def _is_flat_graphic(pil):
    """Screenshots, diagrams, charts: long runs of identical pixels.  Measured
    on full-resolution rows (every n-th row, no resampling) — a downscaled
    thumbnail blends neighbours, and a UI screenshot then read as a photo and
    was JPEG'd, blurring its text."""
    import numpy as np
    a = np.asarray(pil.convert('RGB') if pil.mode not in ('RGB', 'L') else pil)
    if a.ndim == 2:
        a = a[:, :, None]
    h, w = a.shape[:2]
    if w < 2:
        return False
    rows = a[::max(1, h // 200)].astype(np.int16)
    same = np.all(rows[:, 1:] == rows[:, :-1], axis=2).mean()
    return bool(same > 0.55)


def _is_grey(pil):
    import numpy as np
    if pil.mode == 'L':
        return True
    sm = pil.convert('RGB')
    sm.thumbnail((128, 128))
    a = np.asarray(sm, dtype=np.int16)
    return bool(np.abs(a[..., 0] - a[..., 1]).max() <= 3 and np.abs(a[..., 1] - a[..., 2]).max() <= 3)


def _target_size(job, dpi, factor):
    """Pixel size to downsample to, or None if no downsampling is warranted."""
    W, H = job.width, job.height
    if job.w_pt and job.h_pt and job.w_pt > 1 and job.h_pt > 1:
        tw = job.w_pt / 72.0 * dpi
        th = job.h_pt / 72.0 * dpi
    else:                                   # not drawn directly: page-size cap
        tw = (job.page_w_pt or 612) / 72.0 * dpi
        th = (job.page_h_pt or 792) / 72.0 * dpi
    scale = max(tw / W, th / H)             # keep enough pixels on both axes
    if scale * factor >= 1.0:
        return None
    return max(1, round(W * scale)), max(1, round(H * scale))


def _cmyk_to_rgb(pil, icc):
    """CMYK -> sRGB through the image's own profile when it has one (what a
    viewer does with ICCBased CMYK), else Pillow's plain formula (DeviceCMYK)."""
    if icc:
        try:
            from PIL import ImageCms
            src = ImageCms.ImageCmsProfile(io.BytesIO(icc))
            dst = ImageCms.createProfile('sRGB')
            return ImageCms.profileToProfile(pil, src, dst, outputMode='RGB',
                                             renderingIntent=ImageCms.Intent.PERCEPTUAL)
        except Exception:
            pass
    return pil.convert('RGB')


def _to_mode(pil, grey, icc=None):
    if pil.mode == 'CMYK':
        pil = _cmyk_to_rgb(pil, icc)
    if grey:
        return pil.convert('L')
    if pil.mode in ('RGB', 'L'):
        return pil
    return pil.convert('RGB')


def _flate_up(pil):
    """Flate with the PNG 'Up' predictor on every row (/Predictor 12):
    screenshots and diagrams repeat row to row, so the differences are mostly
    zero.  Returns (data, parms)."""
    import numpy as np
    a = np.asarray(pil, dtype=np.uint8)
    if a.ndim == 2:
        a = a[:, :, None]
    h, w, c = a.shape
    rows = a.reshape(h, w * c)
    diff = rows.copy()
    diff[1:] = rows[1:] - rows[:-1]              # uint8 wraps: mod 256
    out = np.empty((h, w * c + 1), dtype=np.uint8)
    out[:, 0] = 2
    out[:, 1:] = diff
    return zlib.compress(out.tobytes(), 9), {'/Predictor': 12, '/Colors': c,
                                              '/BitsPerComponent': 8, '/Columns': w}


def _pack_indices(idx, bpc):
    """Pack palette indices (h x w uint8) into rows of `bpc` bits."""
    import numpy as np
    if bpc == 8:
        return idx.tobytes()
    per = 8 // bpc
    h, w = idx.shape
    pad = (-w) % per
    if pad:
        idx = np.concatenate([idx, np.zeros((h, pad), dtype=np.uint8)], axis=1)
    g = idx.reshape(h, -1, per).astype(np.uint16)
    shifts = np.array([8 - bpc * (i + 1) for i in range(per)], dtype=np.uint16)
    return (g << shifts).sum(axis=2).astype(np.uint8).tobytes()


def _encode_lossless(pil, allow_reduce):
    """Best lossless-looking encoding for a flat graphic: Flate with the Up
    predictor, or an exact palette (<= 256 colours), or — when allowed, for the
    smaller presets — a 256-colour palette.  None if nothing usable."""
    import numpy as np
    cands = []
    data, parms = _flate_up(pil)
    cands.append(Replacement(data=data, filter='/FlateDecode',
                             space='gray' if pil.mode == 'L' else 'rgb', bpc=8,
                             width=pil.size[0], height=pil.size[1], parms=parms,
                             kind='graphic'))
    if pil.mode == 'RGB':
        exact = pil.getcolors(256) is not None
        if exact or allow_reduce:
            try:
                q = pil.quantize(colors=256, method=2 if exact else 0,
                                 dither=0)   # FASTOCTREE / MEDIANCUT, no dither
                pal = q.getpalette()[:3 * (max(q.getextrema()[1], 0) + 1)]
                n = len(pal) // 3
                bpc = 1 if n <= 2 else 2 if n <= 4 else 4 if n <= 16 else 8
                packed = _pack_indices(np.asarray(q, dtype=np.uint8), bpc)
                cands.append(Replacement(data=zlib.compress(packed, 9), filter='/FlateDecode',
                                         space='indexed', bpc=bpc, width=q.size[0],
                                         height=q.size[1], parms=None,
                                         kind='graphic' if exact else 'palette',
                                         palette=bytes(pal)))
            except Exception as e:
                logger.info(f'[compress] palette skipped: {e}')
    return min(cands, key=lambda r: len(r.data)) if cands else None


def _encode_jpeg(pil, quality):
    buf = io.BytesIO()
    pil.save(buf, 'JPEG', quality=quality, optimize=True,
             subsampling=0 if quality >= 85 else 2)
    return buf.getvalue()


class _NotText(Exception):
    pass


def _looks_like_text_scan(pil_l):
    """A page of text/line art: nearly every pixel is near paper or near ink.
    Photos and shaded pages have a broad middle and must stay grey/colour."""
    import numpy as np
    sm = pil_l.copy()
    sm.thumbnail((400, 400))
    a = np.asarray(sm)
    return bool(((a < 70) | (a > 185)).mean() >= _BW_TEXT_FRACTION)


def _otsu(pil_l):
    import numpy as np
    hist = np.bincount(np.asarray(pil_l).ravel(), minlength=256).astype(np.float64)
    total = hist.sum()
    if total == 0:
        return 128
    w = np.cumsum(hist)
    mu = np.cumsum(hist * np.arange(256))
    with np.errstate(divide='ignore', invalid='ignore'):
        between = (mu[-1] * w - mu * total) ** 2 / (w * (total - w))
    between[~np.isfinite(between)] = 0
    return int(np.argmax(between))


def _encode_g4(pil_l):
    """1-bit CCITT Group 4 data for the PDF, or None.  Returns (data, black_is_1)."""
    from PIL import Image
    thr = _otsu(pil_l)
    bw = pil_l.point(lambda v: 255 if v > thr else 0).convert('1')
    buf = io.BytesIO()
    try:
        # One strip, so the G4 data is one contiguous run we can lift out.
        bw.save(buf, 'TIFF', compression='group4', strip_size=2 ** 30)
    except Exception:
        return None
    tif = Image.open(io.BytesIO(buf.getvalue()))
    offs = tif.tag_v2.get(273)
    cnts = tif.tag_v2.get(279)
    photometric = tif.tag_v2.get(262, 0)
    if not offs or not cnts or len(offs) != 1:
        return None                         # multi-strip: not worth assembling
    data = buf.getvalue()[offs[0]:offs[0] + cnts[0]]
    # The G4 codec codes 0 bits as WHITE runs.  With photometric 1
    # (BlackIsZero, Pillow's choice for mode "1") those runs are really our
    # black pixels, which is what /BlackIs1 true tells the PDF reader.
    return data, photometric != 0


class Replacement:
    __slots__ = ('data', 'filter', 'space', 'bpc', 'width', 'height', 'parms', 'kind',
                 'palette')

    def __init__(self, **kw):
        self.palette = None
        for k, v in kw.items():
            setattr(self, k, v)


def transform(job, settings):
    """Decide what to do with one picture.  Returns a Replacement or None."""
    dpi, quality, bw = settings['dpi'], settings['quality'], settings['bw']

    # ── black & white scans ──
    if bw and job.cover >= _BW_COVER and not job.has_smask:
        try:
            if job.kind == 'jpeg':
                im, _ = _decode_jpeg(job)
            else:
                im = job.pil
            im = _to_mode(im, True, job.icc)
            if not _looks_like_text_scan(im):
                raise _NotText()
            size = _target_size(job, min(_BW_MAX_DPI, max(dpi * 2, 200)), 1.0)
            if size:
                im = im.resize(size, resample=3, reducing_gap=2.0)
            g4 = _encode_g4(im)
            if g4 and len(g4[0]) <= job.old_len * _MIN_GAIN:
                data, black_is_1 = g4
                return Replacement(data=data, filter='/CCITTFaxDecode', space='gray', bpc=1,
                                   width=im.size[0], height=im.size[1], kind='bw',
                                   parms={'/K': -1, '/Columns': im.size[0], '/Rows': im.size[1],
                                          '/BlackIs1': bool(black_is_1)})
        except _NotText:
            pass
        except Exception as e:
            logger.info(f'[compress] B&W skipped: {e}')

    if job.kind == 'jpeg':
        size = _target_size(job, dpi, _DOWNSAMPLE_ABOVE)
        try:
            im, est = _decode_jpeg(job, draft_to=size)
        except Exception:
            return None
        recompress = size is not None or (est is not None and est > quality + _REENCODE_MARGIN)
        if not recompress:
            if job.strip_only:              # just lose the ASCII85 wrapper
                return Replacement(data=job.jpeg, filter='/DCTDecode', space=None, bpc=8,
                                   width=job.width, height=job.height, parms=None, kind='unwrap')
            return None
        im = _to_mode(im, False, job.icc) if im.mode == 'CMYK' else im
        grey = _is_grey(im)
        im = _to_mode(im, grey)
        if size and im.size != size:
            im = im.resize(size, resample=1, reducing_gap=2.0)   # LANCZOS
        data = _encode_jpeg(im, quality)
        if len(data) > job.old_len * _MIN_GAIN:
            if job.strip_only:
                return Replacement(data=job.jpeg, filter='/DCTDecode', space=None, bpc=8,
                                   width=job.width, height=job.height, parms=None, kind='unwrap')
            return None
        return Replacement(data=data, filter='/DCTDecode', space='gray' if grey else 'rgb',
                           bpc=8, width=im.size[0], height=im.size[1], parms=None,
                           kind='photo')

    # lossless source
    im = job.pil
    if im is None or im.mode not in ('RGB', 'L', 'CMYK'):
        return None
    if im.mode == 'CMYK':
        im = _to_mode(im, False, job.icc)
    graphic = _is_flat_graphic(im)
    grey = _is_grey(im)
    if graphic:
        size = _target_size(job, dpi, _GRAPHIC_ABOVE)
        im2 = _to_mode(im, grey)
        if size:
            im2 = im2.resize(size, resample=1, reducing_gap=2.0)
        best = _encode_lossless(im2, allow_reduce=settings['quality'] < _PALETTE_REDUCE_BELOW)
        if best is None or len(best.data) > job.old_len * _MIN_GAIN:
            return None
        return best
    size = _target_size(job, dpi, _DOWNSAMPLE_ABOVE)
    im2 = _to_mode(im, grey)
    if size:
        im2 = im2.resize(size, resample=1, reducing_gap=2.0)
    data = _encode_jpeg(im2, quality)
    if len(data) > job.old_len * _MIN_GAIN:
        return None
    return Replacement(data=data, filter='/DCTDecode', space='gray' if grey else 'rgb',
                       bpc=8, width=im2.size[0], height=im2.size[1], parms=None, kind='photo')


# ── Phase 3: write back ───────────────────────────────────────────────────────
def _apply(pikepdf, obj, rep):
    if rep.kind == 'unwrap':
        obj.write(rep.data, filter=pikepdf.Name('/DCTDecode'))
        if '/DecodeParms' in obj:
            del obj['/DecodeParms']
        return
    if rep.parms:
        obj.write(rep.data, filter=pikepdf.Name(rep.filter),
                  decode_parms=pikepdf.Dictionary({k: v for k, v in rep.parms.items()}))
    else:
        obj.write(rep.data, filter=pikepdf.Name(rep.filter))
        if '/DecodeParms' in obj:
            del obj['/DecodeParms']
    if rep.space == 'indexed':
        obj.ColorSpace = pikepdf.Array([pikepdf.Name('/Indexed'), pikepdf.Name('/DeviceRGB'),
                                        len(rep.palette) // 3 - 1,
                                        pikepdf.String(rep.palette)])
    else:
        # Keep an ICC profile only when it still describes the pixels.
        space, icc = _colorspace(pikepdf, obj)
        if not (icc is not None and space == rep.space and rep.bpc == 8):
            obj.ColorSpace = pikepdf.Name('/DeviceGray' if rep.space == 'gray' else '/DeviceRGB')
    obj.BitsPerComponent = rep.bpc
    obj.Width, obj.Height = rep.width, rep.height
    if '/Decode' in obj:
        del obj['/Decode']


def _page_size(page):
    try:
        mb = [float(v) for v in page.mediabox]
        return abs(mb[2] - mb[0]), abs(mb[3] - mb[1])
    except Exception:
        return 612.0, 792.0


def _render_grey(pdf_bytes):
    import numpy as np
    import pypdfium2 as pdfium
    doc = pdfium.PdfDocument(pdf_bytes)
    try:
        return np.asarray(doc[0].render(scale=_VERIFY_SCALE, grayscale=True).to_pil().convert('L'),
                          dtype=np.int16)
    finally:
        doc.close()


def _looks_intact(old_bytes, new_bytes, bw):
    """False if any block of the page changed drastically (a black box, a lost
    picture).  Ordinary JPEG softening never comes close to the limit."""
    import numpy as np
    a, b = _render_grey(old_bytes), _render_grey(new_bytes)
    if a.shape != b.shape:
        return False
    k = _VERIFY_BLOCK
    h, w = (a.shape[0] // k) * k, (a.shape[1] // k) * k
    if h == 0 or w == 0:
        return True
    am = a[:h, :w].reshape(h // k, k, w // k, k).mean(axis=(1, 3))
    bm = b[:h, :w].reshape(h // k, k, w // k, k).mean(axis=(1, 3))
    return float(np.abs(am - bm).max()) <= (_VERIFY_LIMIT_BW if bw else _VERIFY_LIMIT)


# ── Driver ────────────────────────────────────────────────────────────────────
def _workers():
    return max(1, min(8, (os.cpu_count() or 2)))


def _gather(pages):
    """Phase 1 — open every page, collect its distinct pictures (under the lock).
    Returns (jobs, page_maps, opened, unused); the caller closes `opened`."""
    import pikepdf
    from pdf.ocr_utils import _NATIVE_LOCK
    jobs, page_maps, opened, unused_pages = {}, [], [], []
    extras = []
    with _NATIVE_LOCK:
        for pd in pages:
            try:
                pdf = pikepdf.open(io.BytesIO(pd['pdf_bytes']))
            except Exception as e:
                logger.info(f"[compress] page {pd.get('id')} unreadable: {e}")
                opened.append(None)
                page_maps.append([])
                unused_pages.append([])
                extras.append([])
                continue
            page = pdf.pages[0]
            pw, ph = _page_size(page)
            mapping = []
            # Cheap pre-check: a page whose pictures add up to almost nothing
            # (CAD sheets, wiring diagrams) is not worth parsing — its content
            # streams can be tens of MB.
            img_bytes = 0
            for o in pdf.objects:
                if isinstance(o, pikepdf.Stream) and o.get('/Subtype') == '/Image':
                    try:
                        img_bytes += int(o.get('/Length', 0))
                    except Exception:
                        img_bytes += _MIN_PAGE_IMAGE_BYTES
                    if img_bytes >= _MIN_PAGE_IMAGE_BYTES:
                        break
            if img_bytes < _MIN_PAGE_IMAGE_BYTES:
                pdf.close()
                opened.append(None)
                page_maps.append([])
                unused_pages.append([])
                extras.append([])
                continue
            found, unused = _collect_images(pikepdf, page)
            unused_pages.append(unused or [])
            for objgen, rec in found.items():
                try:
                    job = _job_for(pikepdf, rec['obj'], rec, pw, ph)
                except Exception as e:
                    logger.info(f'[compress] image skipped: {e}')
                    job = None
                if job is None:
                    continue
                prev = jobs.get(job.key)
                if prev is None:
                    jobs[job.key] = job
                else:                       # same picture elsewhere: judge it by
                    if job.w_pt and (prev.w_pt or 0) < job.w_pt:   # its largest use
                        prev.w_pt, prev.h_pt = job.w_pt, job.h_pt
                    prev.cover = max(prev.cover, job.cover)
                mapping.append((objgen, job.key))
            # Image streams the page does not draw but still carries: chiefly
            # whole OTHER pages pulled in as the target of a table-of-contents
            # /GoTo link when the document was split.  They are written back
            # with the same replacement, or the saved file stores both.
            drawn = {og for og, _k in mapping} | set(found)
            others = []
            for o in pdf.objects:
                if (isinstance(o, pikepdf.Stream) and o.get('/Subtype') == '/Image'
                        and o.objgen not in drawn):
                    k = _image_key(pikepdf, o)
                    if k is not None:
                        others.append((o.objgen, k))
            extras.append(others)
            opened.append(pdf)
            page_maps.append(mapping)
        for mapping, others in zip(page_maps, extras):
            mapping.extend((og, k) for og, k in others if k in jobs)
    return jobs, page_maps, opened, unused_pages


def _close_all(opened):
    from pdf.ocr_utils import _NATIVE_LOCK
    with _NATIVE_LOCK:
        for pdf in opened:
            if pdf is not None:
                try:
                    pdf.close()
                except Exception:
                    pass


def _transform_all(jobs, settings):
    """Phase 2 — transform each distinct picture once, in parallel (no lock:
    only Pillow/numpy here, and Pillow releases the GIL)."""
    def work(k):
        try:
            return k, transform(jobs[k], settings)
        except Exception as e:
            logger.info(f'[compress] transform failed: {e}')
            return k, None
    keys = list(jobs)
    if not keys:
        return {}
    with ThreadPoolExecutor(_workers()) as ex:
        return dict(ex.map(work, keys))


def _summary(jobs, results):
    saved, kinds = 0, {}
    for k, rep in results.items():
        if rep is not None:
            saved += jobs[k].old_len - len(rep.data)
            kinds[rep.kind] = kinds.get(rep.kind, 0) + 1
    return saved, kinds


def estimate(pages, settings_list):
    """Dry runs for the dialog: pictures are read ONCE, then each settings dict
    is tried.  Returns {'images', 'image_bytes', 'scan_pages', 'results':
    [{'saved', 'kinds'}...]} — `saved` counts each distinct picture once, which
    is how the saved file stores it."""
    t0 = time.perf_counter()
    jobs, page_maps, opened, _unused = _gather(pages)
    _close_all(opened)
    out = []
    for st in settings_list:
        saved, kinds = _summary(jobs, _transform_all(jobs, st))
        out.append({'saved': max(0, saved), 'kinds': kinds})
    scan_keys = {k for k, j in jobs.items() if j.cover >= _BW_COVER}
    scan_pages = sum(1 for m in page_maps if any(k in scan_keys for _og, k in m))
    logger.info(f'[compress] estimate: {len(pages)} pages, {len(jobs)} pictures, '
                f'{len(settings_list)} settings, {time.perf_counter() - t0:.2f}s')
    return {'images': len(jobs), 'image_bytes': sum(j.old_len for j in jobs.values()),
            'scan_pages': scan_pages, 'results': out}


def write_page(pd, reps, pdf, settings, verify=True, unused=()):
    """Phase 3 for one page (caller holds the lock).
    Returns (new bytes or None, reverted?)."""
    import pikepdf
    try:
        if unused:
            xobjs = pdf.pages[0].obj.Resources.XObject
            for name in unused:
                if name in xobjs:
                    del xobjs[name]
        for og, rep in reps:
            _apply(pikepdf, pdf.get_object(og), rep)
        buf = io.BytesIO()
        pdf.save(buf, compress_streams=True,
                 object_stream_mode=pikepdf.ObjectStreamMode.generate)
        new_bytes = buf.getvalue()
    except Exception as e:
        logger.warning(f"[compress] page {pd.get('id')} write failed: {e}")
        return None, False
    if len(new_bytes) >= len(pd['pdf_bytes']):
        return None, False
    if verify:
        try:
            ok = _looks_intact(pd['pdf_bytes'], new_bytes, settings['bw'])
        except Exception as e:
            logger.info(f'[compress] verify could not run: {e}')
            ok = False
        if not ok:
            logger.warning(f"[compress] verify: page {pd.get('id')} changed too much "
                           f"- kept the original")
            return None, True
    return new_bytes, False


def run(pages, settings, *, verify=True, progress=None, thumbnail=None):
    """Compress `pages` (session page dicts, changed IN PLACE) with `settings`.

    Returns {'pages': {page_id: {'replaced', 'reverted', 'thumbnail'}},
    'kinds', 'images', 'secs'}.  `progress(done, total)` is called per page.
    `thumbnail` is pdf_core.render_page_thumbnail (passed in: import cycle)."""
    import pikepdf
    from pdf.ocr_utils import _NATIVE_LOCK
    t0 = time.perf_counter()
    total = len(pages)
    jobs, page_maps, opened, unused_pages = _gather(pages)
    results = _transform_all(jobs, settings)
    _saved, kinds = _summary(jobs, results)

    out_pages = {}
    for i, (pd, pdf, mapping, unused) in enumerate(zip(pages, opened, page_maps, unused_pages)):
        info = {'replaced': False, 'reverted': False, 'thumbnail': None}
        out_pages[pd['id']] = info
        reps = [(og, results[k]) for og, k in mapping if results.get(k) is not None]
        with _NATIVE_LOCK:
            try:
                if pdf is not None and (reps or unused):
                    new_bytes, info['reverted'] = write_page(pd, reps, pdf, settings,
                                                             verify and bool(reps), unused)
                    if info['reverted'] and settings['bw']:
                        # A page B&W would ruin (photos): compress it in colour.
                        pdf.close()
                        pdf = pikepdf.open(io.BytesIO(pd['pdf_bytes']))
                        colour = dict(settings, bw=False)
                        reps = [(og, transform(jobs[k], colour)) for og, k in mapping]
                        reps = [(og, r) for og, r in reps if r is not None]
                        if reps or unused:
                            new_bytes, info['reverted'] = write_page(pd, reps, pdf, colour,
                                                                     verify and bool(reps), unused)
                    if new_bytes is not None:
                        pd['pdf_bytes'] = new_bytes
                        info['replaced'] = True
                        if thumbnail is not None:
                            try:
                                pd['thumbnail'] = thumbnail(new_bytes, 0)
                            except Exception:
                                pass
                        info['thumbnail'] = pd.get('thumbnail')
            finally:
                if pdf is not None:
                    pdf.close()
        if progress:
            progress(i + 1, total)

    secs = round(time.perf_counter() - t0, 2)
    logger.info(f"[compress] {total} pages, {len(jobs)} distinct pictures, "
                f"{sum(1 for v in out_pages.values() if v['replaced'])} pages changed, "
                f"{sum(1 for v in out_pages.values() if v['reverted'])} reverted, "
                f"kinds={kinds}, settings={settings}, {secs}s")
    return {'pages': out_pages, 'kinds': kinds, 'images': len(jobs), 'secs': secs}
