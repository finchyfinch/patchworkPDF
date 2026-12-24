"""Page pictures for the viewer, and the repairs pdfium needs first."""
import base64
import io
import logging
from pdf.ocr_utils import _NATIVE_LOCK

logger = logging.getLogger(__name__)


# ── Native library lock (see module docstring for full explanation) ───────────
# _NATIVE_LOCK is imported from ocr_utils so editor.py shares the same lock
# object.  Serialises ALL pdfium and pikepdf/QPDF calls across the whole app.
_PIKEPDF_LOCK = _NATIVE_LOCK  # alias used inside _normalize_page_for_pdfium

# Render scale for the viewer (points → pixels).  2.0 (≈144 DPI) gives crisp
# display at fit/100% without blowing up memory.  This is the *base* (logical)
# scale: overlay coordinate math on the client is calibrated to it.  When the
# user zooms in, the client requests a fresh, higher-scale render of the focused
# page (see _render_page's `scale` arg and the /api/viewer/render `scale` param)
# so text stays sharp instead of being upscaled from this base raster.
VIEWER_SCALE = 2.0

# Cap the rendered output at this many pixels (w × h).  Pages larger than this
# limit are rendered at a proportionally reduced scale so pdfium never attempts
# a very large bitmap allocation.  6 MP keeps A2/A3/letter sharp at the base
# scale; larger engineering drawings render at a slightly lower base scale.
_MAX_RENDER_PIXELS = 6_000_000

# Larger budget for zoom-in re-renders of a *single* focused page.  Only one
# page is held at high resolution at a time, so a bigger transient allocation is
# acceptable.  ~30 MP lets a D-size (22×34") sheet reach ≈200 DPI (vs ≈89 DPI
# under the base cap) and keeps letter/A-size pages crisp to the top zoom level.
# Tunable: raise for sharper large-format zoom at the cost of memory/render time.
_MAX_RENDER_PIXELS_HI = 30_000_000

# Never ask pdfium for a scale beyond this, regardless of zoom — an upper guard
# on render time and bitmap size for the focused page.
_MAX_RENDER_SCALE = 8.0

# Device spaces we can re-label an Indexed palette into: the palette entries
# already hold device values, so mapped pixels tagged with these render the same
# colours the Indexed image did.
_NCOMP_TO_CS = {1: '/DeviceGray', 3: '/DeviceRGB', 4: '/DeviceCMYK'}

# Base colorspace names that carry device values, and how many components each
# palette entry occupies.
_BASE_CS_NCOMP = {
    '/DeviceGray': 1, '/CalGray': 1, '/G': 1,
    '/DeviceRGB':  3, '/CalRGB':  3, '/RGB': 3,
    '/DeviceCMYK': 4, '/CMYK':    4,
}


def _indexed_base_ncomp(base_cs):
    """Components per palette entry for an Indexed colorspace's base.

    Returns None when the base isn't something we can faithfully re-label —
    /Lab, /Separation and /DeviceN store values that only mean anything after a
    tint transform or conversion we don't perform, so those images are left
    alone rather than rewritten into wrong colours.

    Getting this wrong is not a subtle matter of shade: an ICCBased-CMYK palette
    (N 4) read as one component per entry slices the palette apart mid-entry and
    renders the image near-black.
    """
    import pikepdf
    if isinstance(base_cs, pikepdf.Name):
        return _BASE_CS_NCOMP.get(str(base_cs))
    if isinstance(base_cs, pikepdf.Array) and len(base_cs) > 0:
        family = str(base_cs[0])
        if family == '/ICCBased' and len(base_cs) > 1:
            try:
                n = int(base_cs[1].stream_dict.get('/N', 0))
            except Exception:
                return None
            return n if n in _NCOMP_TO_CS else None
        # /CalRGB and /CalGray are arrays too: [/CalRGB <<dict>>]
        return _BASE_CS_NCOMP.get(family)
    return None


def _normalize_page_for_pdfium(pdf_bytes):
    """Normalize PDF image streams that crash pdfium on Windows rendering.

    Two distinct bugs are addressed:

    Strategy A — [/FlateDecode /DCTDecode] dual-filter JPEG images:
      The outer zlib wrapper is decoded with Python's zlib and the stream is
      re-stored with only /DCTDecode.  pdfium's internal buffer management
      makes incorrect size assumptions about the intermediate inflate output
      at full render scale, causing 0xC0000374 heap corruption.

    Strategy B — Indexed colorspace images, or [/FlateDecode /CCITTFaxDecode]:
      These are fully decoded through QPDF (via pikepdf read_bytes) and
      re-encoded as a plain FlateDecode-compressed DeviceGray / DeviceRGB
      image.  Pdfium has a null-pointer dereference (access violation at
      0x2C) when rendering 1-bpc Indexed/DeviceRGB images, regardless of
      the filter chain.

    Returns the original bytes unchanged if no fix was needed or on error.
    """
    logger.debug('normalize: entry')
    try:
        logger.debug('normalize: importing pikepdf')
        import pikepdf, zlib
        import numpy as np
        logger.debug('normalize: pikepdf imported OK')

        # Serialise all QPDF operations — QPDF global init is not thread-safe;
        # concurrent first-open calls corrupt the CRT heap causing pdfium to
        # crash in doc.close() with STATUS_BREAKPOINT.
        logger.debug('normalize: acquiring PIKEPDF_LOCK')
        with _PIKEPDF_LOCK:
            logger.debug('normalize: lock acquired, opening PDF with pikepdf')
            with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
                logger.debug(f'normalize: open OK, {len(pdf.pages)} page(s)')
                changed = False
                for page in pdf.pages:
                    xobjs = page.resources.get('/XObject')
                    if xobjs is None:
                        continue
                    for key in list(xobjs.keys()):
                        xobj = xobjs[key]
                        if not isinstance(xobj, pikepdf.Stream):
                            continue
                        if xobj.stream_dict.get('/Subtype') != pikepdf.Name('/Image'):
                            continue

                        f  = xobj.stream_dict.get('/Filter')
                        cs = xobj.stream_dict.get('/ColorSpace')

                        flist   = list(f)  if isinstance(f,  pikepdf.Array) else ([f]  if f  is not None else [])
                        cs_list = list(cs) if isinstance(cs, pikepdf.Array) else None

                        is_dual_flate = (len(flist) >= 2 and flist[0] == pikepdf.Name('/FlateDecode'))
                        is_indexed    = (cs_list is not None and str(cs_list[0]) == '/Indexed')

                        logger.debug(f'normalize: image xobj {key} filters={flist} indexed={is_indexed}')

                        if not is_dual_flate and not is_indexed:
                            logger.debug(f'normalize: xobj {key} skipped (no match)')
                            continue

                        # ── Strategy A: [/FlateDecode /DCTDecode], no Indexed CS ──
                        if (is_dual_flate and not is_indexed
                                and len(flist) == 2
                                and flist[1] == pikepdf.Name('/DCTDecode')):
                            logger.debug(f'normalize: xobj {key} strategy A (strip outer FlateDecode)')
                            raw = xobj.read_raw_bytes()
                            try:
                                inflated = zlib.decompress(raw)
                            except zlib.error:
                                try:
                                    inflated = zlib.decompress(raw, wbits=-15)
                                except zlib.error:
                                    continue
                            dp = xobj.stream_dict.get('/DecodeParms')
                            dct_dp = None
                            if dp is not None:
                                dplist = list(dp) if isinstance(dp, pikepdf.Array) else [dp]
                                if len(dplist) > 1 and dplist[1] != pikepdf.Name('/Null'):
                                    dct_dp = dplist[1]
                            if dct_dp is not None:
                                xobj.write(inflated, filter=pikepdf.Name('/DCTDecode'),
                                           decode_parms=dct_dp)
                            else:
                                xobj.write(inflated, filter=pikepdf.Name('/DCTDecode'))
                            changed = True
                            continue

                        # ── Strategy B: full decode → plain FlateDecode re-encode ──
                        logger.debug(f'normalize: xobj {key} strategy B (full decode)')
                        try:
                            decoded = xobj.read_bytes()   # QPDF decodes all filters
                        except Exception:
                            continue

                        width  = int(xobj.stream_dict['/Width'])
                        height = int(xobj.stream_dict['/Height'])
                        bpc    = int(xobj.stream_dict.get('/BitsPerComponent', 8))

                        try:
                            if is_indexed:
                                base_cs  = cs_list[1]
                                hival    = int(cs_list[2])
                                lut_obj  = cs_list[3]
                                if isinstance(lut_obj, pikepdf.Stream):
                                    lut_bytes = bytes(lut_obj.read_bytes())
                                else:
                                    lut_bytes = bytes(lut_obj)
                                n_comp = _indexed_base_ncomp(base_cs)
                                if n_comp is None:
                                    logger.debug(f'normalize: xobj {key} left alone '
                                       f'(unmappable Indexed base {base_cs})')
                                    continue
                                if len(lut_bytes) < n_comp * (hival + 1):
                                    logger.debug(f'normalize: xobj {key} left alone (short palette)')
                                    continue
                                lut = np.frombuffer(lut_bytes[:n_comp * (hival + 1)],
                                                    dtype=np.uint8).reshape(hival + 1, n_comp)

                                if bpc == 1:
                                    row_bytes = (width + 7) // 8
                                    arr     = np.frombuffer(bytes(decoded)[:row_bytes * height],
                                                            dtype=np.uint8)
                                    indices = np.unpackbits(arr).reshape(
                                        height, row_bytes * 8)[:, :width]
                                elif bpc == 8:
                                    indices = np.frombuffer(bytes(decoded)[:width * height],
                                                            dtype=np.uint8).reshape(height, width)
                                else:
                                    continue

                                indices = np.clip(indices, 0, hival)
                                mapped  = lut[indices]    # (height, width, n_comp)

                                # Prefer DeviceGray when an RGB palette is greyscale
                                if (n_comp == 3
                                        and np.all(lut[:, 0] == lut[:, 1])
                                        and np.all(lut[:, 0] == lut[:, 2])):
                                    raw_pixels = mapped[:, :, 0].tobytes()
                                    new_cs     = '/DeviceGray'
                                else:
                                    raw_pixels = mapped.tobytes()
                                    new_cs     = _NCOMP_TO_CS[n_comp]
                            else:
                                # Dual non-JPEG filter, no Indexed CS
                                raw_pixels = bytes(decoded)
                                cur_cs = xobj.stream_dict.get('/ColorSpace')
                                if cur_cs is None:
                                    continue
                                new_cs = (str(cur_cs) if isinstance(cur_cs, pikepdf.Name)
                                          else str(list(cur_cs)[0]))
                        except Exception:
                            continue

                        compressed = zlib.compress(raw_pixels, level=1)
                        xobj.write(compressed, filter=pikepdf.Name('/FlateDecode'))
                        xobj.stream_dict['/ColorSpace']       = pikepdf.Name(new_cs)
                        xobj.stream_dict['/BitsPerComponent'] = 8
                        if '/DecodeParms' in xobj.stream_dict:
                            del xobj.stream_dict['/DecodeParms']
                        # Drop any /Decode array carried over from the source image.
                        # An Indexed source has a 2-entry Decode ([0 hival], mapping
                        # samples to palette indices); the pixels are now fully-mapped
                        # DeviceRGB/DeviceGray values, so that array is invalid for the
                        # new colorspace.  pdfium reads the stale 2-entry array on a
                        # 3-component DeviceRGB image as "keep R, zero G and B", turning
                        # the whole image pure red.  The default decode is correct here.
                        if '/Decode' in xobj.stream_dict:
                            del xobj.stream_dict['/Decode']
                        changed = True

                if not changed:
                    logger.debug('normalize: no changes needed, returning original bytes')
                    return pdf_bytes
                logger.debug('normalize: saving modified PDF')
                buf = io.BytesIO()
                pdf.save(buf)
                result = buf.getvalue()
                logger.debug(f'normalize: done, returning {len(result)} bytes')
                return result

    except Exception as _ex:
        logger.debug(f'normalize: exception caught: {type(_ex).__name__}: {_ex}')
        return pdf_bytes


def _render_page(pdf_bytes, scale=VIEWER_SCALE, max_pixels=_MAX_RENDER_PIXELS):
    """Render a PDF page to a base64 PNG.

    Returns (image_b64, page_w_pts, page_h_pts, actual_scale).
    actual_scale may be less than the requested scale if the page is large
    enough to exceed *max_pixels*; callers must use it for coordinate
    transforms rather than assuming the requested scale.

    Zoom-in re-renders pass a higher `scale` (and `max_pixels=_MAX_RENDER_PIXELS_HI`)
    so the focused page is rasterized sharp at the current zoom rather than the
    base VIEWER_SCALE raster being upscaled by the client.
    """
    scale = min(scale, _MAX_RENDER_SCALE)
    logger.debug('render: entry')
    import pypdfium2 as pdfium
    logger.debug('render: normalizing')
    pdf_bytes = _normalize_page_for_pdfium(pdf_bytes)  # pikepdf lock held inside
    logger.debug('render: acquiring NATIVE_LOCK for pdfium')
    with _NATIVE_LOCK:
        logger.debug('render: creating pdfium PdfDocument')
        doc = pdfium.PdfDocument(pdf_bytes)
        logger.debug('render: PdfDocument created')
        try:
            logger.debug('render: getting page 0')
            page   = doc[0]
            page_w = page.get_width()
            page_h = page.get_height()
            # Cap render size so very large pages don't trigger pdfium edge cases.
            actual_scale = min(scale, (max_pixels / (page_w * page_h)) ** 0.5)
            logger.debug(f'render: page {page_w:.1f}x{page_h:.1f}pt, scale={actual_scale:.3f}')
            logger.debug('render: calling page.render()')
            bitmap = page.render(scale=actual_scale)
            logger.debug('render: render done, converting to PIL')
            img = bitmap.to_pil()   # copies pixel data into PIL; no longer needs pdfium
        finally:
            logger.debug('render: closing doc')
            doc.close()
            logger.debug('render: doc closed')
    # PIL/PNG encoding is pure Python — runs outside the native lock
    logger.debug('render: encoding PNG')
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    buf.seek(0)
    result = base64.b64encode(buf.read()).decode('utf-8')
    logger.debug('render: done')
    return result, page_w, page_h, actual_scale


def _render_thumb_b64(pdf_bytes):
    """Render page 0 to a ~200px-wide base64 PNG thumbnail."""
    try:
        import pypdfium2 as pdfium
        with _NATIVE_LOCK:
            doc = pdfium.PdfDocument(pdf_bytes)
            try:
                pg  = doc[0]
                sc  = 200 / pg.get_width()
                bmp = pg.render(scale=sc)
                img = bmp.to_pil()
            finally:
                doc.close()
        buf = io.BytesIO()
        img.save(buf, format='PNG')
        buf.seek(0)
        return base64.b64encode(buf.read()).decode('utf-8')
    except Exception:
        return None
