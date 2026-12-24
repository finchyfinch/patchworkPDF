"""Working inside a page's content stream: where injected text lands, and
removing text and picture areas for good."""
from pypdf.generic import ArrayObject
from pypdf.generic import DictionaryObject
from pypdf.generic import NameObject
import io
import logging
import re
from pdf.ocr_utils import _NATIVE_LOCK

logger = logging.getLogger(__name__)


def _get_injection_ctm(pypdf_page):
    """
    Detect the effective CTM at the END of the content stream.
    This is what newly appended content will see as its starting CTM.

    Only cm operators at q/Q nesting depth 0 persist to end of stream.
    Operators inside q/Q pairs are undone by Q and do NOT affect appended content.
    Returns (a,b,c,d,e,f) or None if identity.

    Uses raw content stream tokenisation rather than extract_text() visitor,
    because extract_text() fires no callbacks on image-only (scanned) pages.
    """

    def _is_nontrivial(a, b, c, d, e, f):
        # Only the identity matrix is trivial; any scaling/rotation/translation
        # must be detected so its inverse is pre-applied before injected markup.
        # Previously this returned False for any positive-scaling matrix, which
        # caused markup on scanner-generated PDFs (depth-0 scaling CTM such as
        # "0.24 0 0 0.24 0 0 cm") to be rendered at the wrong size/position.
        return not (abs(a - 1.0) < 0.001 and abs(d - 1.0) < 0.001 and
                    abs(b) < 0.001 and abs(c) < 0.001 and
                    abs(e) < 0.001 and abs(f) < 0.001)

    # Read raw content stream bytes
    try:
        contents = pypdf_page.get('/Contents')
        if contents is None:
            return None

        obj = contents.get_object() if hasattr(contents, 'get_object') else contents
        if isinstance(obj, ArrayObject):
            raw = b'\n'.join(
                o.get_object().get_data() for o in obj
                if hasattr(o.get_object(), 'get_data')
            )
        elif hasattr(obj, 'get_data'):
            raw = obj.get_data()
        else:
            return None
    except Exception:
        return None

    # Tokenise: split on whitespace, collect runs of 6 numbers followed by 'cm'
    tokens = raw.split()
    depth = 0
    top_level_ctms = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == b'q':
            depth += 1
        elif tok == b'Q':
            depth = max(0, depth - 1)
        elif tok == b'cm' and i >= 6 and depth == 0:
            try:
                nums = [float(tokens[i-6+j]) for j in range(6)]
                a,b,c,d,e,f = nums
                if _is_nontrivial(a,b,c,d,e,f):
                    top_level_ctms.append((round(a,6),round(b,6),round(c,6),
                                           round(d,6),round(e,6),round(f,6)))
            except Exception:
                pass
        i += 1

    if top_level_ctms:
        # Return the LAST top-level cm (cumulative effect at end of stream)
        return top_level_ctms[-1]
    return None


def _invert_matrix(a,b,c,d,e,f):
    """Compute inverse of 2D affine matrix."""
    det = a*d - b*c
    if abs(det) < 1e-10:
        return None
    return d/det, -b/det, -c/det, a/det, (c*f-d*e)/det, (b*e-a*f)/det


def _ensure_extgstate(writer, page, alpha):
    """Ensure an ExtGState with the given non-stroke and stroke alpha is in the
    page /Resources. Returns the resource name (e.g. '/GS1')."""
    resources = page.get('/Resources')
    if hasattr(resources, 'get_object'):
        resources = resources.get_object()
    if resources is None:
        resources = DictionaryObject()
        page[NameObject('/Resources')] = resources

    ext_gs = resources.get('/ExtGState')
    if hasattr(ext_gs, 'get_object'):
        ext_gs = ext_gs.get_object()
    if ext_gs is None:
        ext_gs = DictionaryObject()
        resources[NameObject('/ExtGState')] = ext_gs

    # Reuse an existing entry with matching alpha if present
    for k, v in ext_gs.items():
        try:
            gs_obj = v.get_object() if hasattr(v, 'get_object') else v
            ca = gs_obj.get('/ca')
            CA = gs_obj.get('/CA')
            if ca is not None and abs(float(ca) - alpha) < 1e-4 and \
               CA is not None and abs(float(CA) - alpha) < 1e-4:
                return str(k)
        except Exception:
            pass

    # Pick next /GSn name
    nums = []
    for k in ext_gs.keys():
        try:
            nums.append(int(str(k).lstrip('/GS').lstrip('GS')))
        except Exception:
            pass
    next_num = max(nums, default=0) + 1
    new_name = '/GS' + str(next_num)

    from pypdf.generic import FloatObject
    gs_dict = DictionaryObject({
        NameObject('/Type'): NameObject('/ExtGState'),
        NameObject('/ca'):   FloatObject(alpha),
        NameObject('/CA'):   FloatObject(alpha),
    })
    ext_gs[NameObject(new_name)] = writer._add_object(gs_dict)
    return new_name


def _tokenize_pdf_stream(data):
    """Tokenize raw PDF content stream bytes into (start, end, type, value) tuples.
    Types: 'op', 'num', 'str', 'name', 'arr_open', 'arr_close', 'dict_open', 'dict_close'.
    Correctly skips string literals and comments so operator tokens are unambiguous.
    """
    tokens = []
    i = 0
    n = len(data)
    DELIMITERS = frozenset(b' \t\r\n\x00\x0c()[]<>{}/%')

    while i < n:
        b = data[i]
        # Whitespace
        if b in (0x00, 0x09, 0x0A, 0x0C, 0x0D, 0x20):
            i += 1
            continue
        # Comment
        if b == 0x25:  # '%'
            while i < n and data[i] not in (0x0A, 0x0D):
                i += 1
            continue
        # Literal string (...)
        if b == 0x28:
            start = i
            i += 1
            depth = 1
            while i < n and depth > 0:
                ch = data[i]
                if ch == 0x5C:   # backslash escape
                    i += 2
                elif ch == 0x28:
                    depth += 1; i += 1
                elif ch == 0x29:
                    depth -= 1; i += 1
                else:
                    i += 1
            tokens.append((start, i, 'str', bytes(data[start:i])))
            continue
        # Dictionary << or hex string <...>
        if b == 0x3C:
            if i + 1 < n and data[i + 1] == 0x3C:
                tokens.append((i, i + 2, 'dict_open', b'<<'))
                i += 2
            else:
                start = i
                i += 1
                while i < n and data[i] != 0x3E:
                    i += 1
                i += 1
                tokens.append((start, i, 'str', bytes(data[start:i])))
            continue
        # >> or stray >
        if b == 0x3E:
            if i + 1 < n and data[i + 1] == 0x3E:
                tokens.append((i, i + 2, 'dict_close', b'>>'))
                i += 2
            else:
                i += 1
            continue
        # Array brackets
        if b == 0x5B:
            tokens.append((i, i + 1, 'arr_open', b'['))
            i += 1; continue
        if b == 0x5D:
            tokens.append((i, i + 1, 'arr_close', b']'))
            i += 1; continue
        # Name
        if b == 0x2F:
            start = i
            i += 1
            while i < n and data[i] not in DELIMITERS:
                i += 1
            tokens.append((start, i, 'name', bytes(data[start:i])))
            continue
        # Number or operator
        start = i
        while i < n and data[i] not in DELIMITERS:
            i += 1
        tok = bytes(data[start:i])
        if tok:
            try:
                float(tok)
                tokens.append((start, i, 'num', tok))
            except ValueError:
                tokens.append((start, i, 'op', tok))

    return tokens


def _scrub_injections_at_positions(stream_bytes, target_xys, tolerance=3.0):
    """Remove emit_text BT..ET blocks (tagged '% pw_inj') whose Tm x,y position
    matches any of the given target coordinates within tolerance.

    Works cross-session: every block written by emit_text carries a '% pw_inj'
    marker in the stream itself, so we can find and remove old injections even
    when covered_text_bboxes is empty (new server session).

    target_xys  : list of (x, y) floats — the emission positions of words
                  that are about to be re-injected this pass.
    tolerance   : max distance in PDF points for a position to be considered
                  a match (default 3.0 — word bboxes are typically 5+ pt apart).
    """
    if not target_xys or not stream_bytes:
        return stream_bytes

    marker_pat = re.compile(rb'% pw_inj [0-9a-f]{8}')
    # Matches our '%.6f %.6f %.6f %.6f %.3f %.3f Tm' format
    tm_pat = re.compile(
        rb'[-+]?\d+\.\d+\s+[-+]?\d+\.\d+\s+[-+]?\d+\.\d+\s+[-+]?\d+\.\d+\s+'
        rb'([-+]?\d+\.?\d*)\s+([-+]?\d+\.?\d*)\s+Tm'
    )

    matches = list(marker_pat.finditer(stream_bytes))
    removed = 0
    # Process in reverse so removals don't shift earlier offsets
    for m in reversed(matches):
        marker_start = m.start()
        et_pos = stream_bytes.find(b'ET', marker_start)
        if et_pos == -1:
            continue
        block = stream_bytes[marker_start:et_pos + 2]
        tm_m = tm_pat.search(block)
        if not tm_m:
            continue
        try:
            inj_x = float(tm_m.group(1))
            inj_y = float(tm_m.group(2))
        except (ValueError, IndexError):
            continue
        for tx, ty in target_xys:
            if abs(inj_x - tx) <= tolerance and abs(inj_y - ty) <= tolerance:
                et_end = et_pos + 2
                while et_end < len(stream_bytes) and stream_bytes[et_end:et_end+1] in (b'\n', b'\r', b' '):
                    et_end += 1
                logger.debug(f"[SCRUB-POS] removed old injection ({inj_x:.3f},{inj_y:.3f}) "
                             f"→ target ({tx:.3f},{ty:.3f})")
                stream_bytes = stream_bytes[:marker_start] + stream_bytes[et_end:]
                removed += 1
                break
    if removed:
        logger.debug(f"[SCRUB-POS] total old injections removed: {removed}")
    return stream_bytes


def _scrub_text_under_redactions(stream_bytes, redact_rects, ctm=None):
    """Surgically remove text-show operators (Tj/TJ/'/\") whose cursor position
    falls within a redaction rectangle, leaving the rest of each BT..ET block intact.

    redact_rects : list of (x1, y1, x2, y2) in raw PDF page space (y-up).
    ctm          : (a,b,c,d,e,f) matrix active at stream start, or None for identity.
                   Applied to text-matrix positions to convert them to page space.

    Per-operator removal: only the matching text-show op and its preceding operand
    tokens are skipped.  Unaffected runs in the same BT..ET block are preserved,
    which avoids stripping whole paragraphs or pages when the PDF generator places
    many text runs inside a single BT..ET block (e.g. LaTeX, InDesign).
    """
    if not redact_rects or not stream_bytes:
        return stream_bytes

    pad = 4.0  # tolerance in points

    def page_pos(x, y):
        if ctm is None:
            return x, y
        a, b, c, d, e, f = ctm
        return a * x + c * y + e, b * x + d * y + f

    def in_redact(x, y):
        px, py = page_pos(x, y)
        for rx1, ry1, rx2, ry2 in redact_rects:
            if rx1 - pad <= px <= rx2 + pad and ry1 - pad <= py <= ry2 + pad:
                return True
        return False

    data = bytearray(stream_bytes)
    tokens = _tokenize_pdf_stream(data)

    output_parts = []
    prev_end = 0
    j = 0
    total = len(tokens)

    while j < total:
        tok_start, tok_end, tok_type, tok_val = tokens[j]

        if tok_type == 'op' and tok_val == b'BT':
            # Flush content before this BT block
            output_parts.append(bytes(data[prev_end:tok_start]))

            bt_start = tok_start
            j += 1

            cur_x = cur_y = 0.0
            line_x = line_y = 0.0
            text_leading = 0.0
            num_stack = []
            et_end = tok_end  # fallback if no ET found

            # skip_ranges: list of (byte_start, byte_end) to omit from the block.
            # Each entry covers a redacted text-show operator and its operand(s).
            # pending_start tracks where the current operand sequence begins (in bytes)
            # — reset to the end of every operator so it always points to the first
            # byte of the operands for the *next* upcoming operator.
            skip_ranges = []
            pending_start = tok_end  # operands for first inner op start after BT

            while j < total:
                ts, te, tt, tv = tokens[j]

                if tt == 'op' and tv == b'ET':
                    et_end = te
                    j += 1
                    break

                if tt == 'op':
                    op = tv
                    if op in (b'Tj', b'TJ', b"'", b'"'):
                        if in_redact(cur_x, cur_y):
                            # Mark the operand(s) + operator as a skip range
                            skip_ranges.append((pending_start, te))
                            logger.debug(f"[REDACT SCRUB] Removed {tv.decode()} at "
                                         f"stream ({cur_x:.1f},{cur_y:.1f})")
                        # ' and " also advance the text line
                        if op in (b"'", b'"'):
                            line_y -= text_leading
                            cur_x, cur_y = line_x, line_y
                    elif op == b'Tm' and len(num_stack) >= 6:
                        cur_x = num_stack[-2]
                        cur_y = num_stack[-1]
                        line_x, line_y = cur_x, cur_y
                    elif op in (b'Td', b'TD') and len(num_stack) >= 2:
                        line_x += num_stack[-2]
                        line_y += num_stack[-1]
                        cur_x, cur_y = line_x, line_y
                    elif op == b'TL' and len(num_stack) >= 1:
                        text_leading = num_stack[-1]
                    elif op == b'T*':
                        line_y -= text_leading
                        cur_x, cur_y = line_x, line_y

                    num_stack = []
                    pending_start = te  # next operator's operands start here
                else:
                    # Operand token — update num_stack for position tracking
                    if tt == 'num':
                        try:
                            num_stack.append(float(tv))
                        except ValueError:
                            num_stack = []
                    else:
                        num_stack = []

                j += 1

            # Emit the block, skipping the collected redaction ranges
            pos = bt_start
            for skip_s, skip_e in skip_ranges:
                output_parts.append(bytes(data[pos:skip_s]))
                pos = skip_e
            output_parts.append(bytes(data[pos:et_end]))

            prev_end = et_end
            continue

        j += 1

    output_parts.append(bytes(data[prev_end:]))
    result = b''.join(output_parts)
    logger.debug(f"[REDACT SCRUB] stream {len(stream_bytes)} → {len(result)} bytes "
                 f"({len(stream_bytes)-len(result)} removed)")
    return result


def _burn_redactions_into_images(pdf_bytes, redact_rects):
    """Destroy image pixels that fall under a redaction rectangle.

    Complements _scrub_text_under_redactions (which removes native *vector*
    text): here we paint solid black over the region of every image XObject that
    lies beneath a redaction box, so a scanned page or an embedded photo cannot
    be recovered by simply deleting the black cover rectangle drawn on top of it.
    Without this, redaction over image content is purely cosmetic — the sensitive
    pixels remain in the file — which breaks the tool's "permanently baked in"
    promise for the common scanned-document case.

    redact_rects : list of (x1, y1, x2, y2) in raw content-stream (MediaBox)
                   space, y-up — the same space extract_pdf_images resolves image
                   placements in, so placement CTMs and redaction rects compare
                   directly.

    Returns modified PDF bytes (or the original when nothing intersects / on a
    fatal error).  Fails SAFE: an intersecting image that cannot be decoded to
    paint precisely is blacked out in full rather than left recoverable.

    Known limitation: text painted via a Form XObject (rather than the page
    content stream) is scrubbed by _scrub_text_under_redactions only if it lives
    in the page stream; text inside nested XObjects is not reached.  Image content
    — the primary leak for scanned pages — is handled here regardless of nesting
    depth of the *image*, because we resolve placements from the page stream CTM.
    """
    if not redact_rects or not pdf_bytes:
        return pdf_bytes
    try:
        import pikepdf
        import zlib
        from PIL import ImageDraw as _PDraw
    except Exception as exc:
        logger.error(f"[REDACT] imaging libs unavailable, cannot burn images: {exc}")
        return pdf_bytes

    def _mat_mul(A, B):
        a1, b1, c1, d1, e1, f1 = A
        a2, b2, c2, d2, e2, f2 = B
        return (a1 * a2 + b1 * c2, a1 * b2 + b1 * d2,
                c1 * a2 + d1 * c2, c1 * b2 + d1 * d2,
                e1 * a2 + f1 * c2 + e2, e1 * b2 + f1 * d2 + f2)

    with _NATIVE_LOCK:
        try:
            pdf = pikepdf.open(io.BytesIO(pdf_bytes))
        except Exception as exc:
            logger.error(f"[REDACT] could not open PDF to burn images: {exc}")
            return pdf_bytes
        try:
            page = pdf.pages[0]
            res = page.get('/Resources')
            xobjs = res.get('/XObject') if res is not None else None
            if not xobjs:
                return pdf_bytes

            # Concatenate the decoded page content stream operators.
            contents = page.get('/Contents')
            if isinstance(contents, pikepdf.Array):
                raw = b'\n'.join(bytes(s.read_bytes()) for s in contents
                                 if isinstance(s, pikepdf.Stream))
            elif isinstance(contents, pikepdf.Stream):
                raw = bytes(contents.read_bytes())
            else:
                return pdf_bytes

            # Walk operators tracking the CTM stack; record each image Do
            # placement (an XObject may be placed more than once).
            ctm = (1, 0, 0, 1, 0, 0)
            q_stack = []
            buf = []
            placements = {}   # xobj_name -> [ctm, ...]
            for tok in raw.split():
                if tok == b'q':
                    q_stack.append(ctm); buf = []
                elif tok == b'Q':
                    if q_stack:
                        ctm = q_stack.pop()
                    buf = []
                elif tok == b'cm' and len(buf) >= 6:
                    try:
                        ctm = _mat_mul(ctm, tuple(float(buf[-6 + j]) for j in range(6)))
                    except Exception:
                        pass
                    buf = []
                elif tok == b'Do' and buf:
                    name = buf[-1].decode('latin-1', 'replace').lstrip('/')
                    placements.setdefault(name, []).append(ctm)
                    buf = []
                else:
                    buf.append(tok)

            changed = False
            for name, ctms in placements.items():
                try:
                    obj = xobjs.get('/' + name)
                except Exception:
                    obj = None
                if not isinstance(obj, pikepdf.Stream):
                    continue
                if str(obj.get('/Subtype', '')) != '/Image':
                    continue
                W = int(obj.get('/Width', 0) or 0)
                H = int(obj.get('/Height', 0) or 0)
                if W <= 0 or H <= 0:
                    continue

                # Collect the pixel boxes (per placement × redaction rect) to
                # black out.  Redaction rect corners are mapped through the
                # inverse placement CTM into image unit space, then to pixels
                # (image row 0 = top, i.e. v = 1).
                boxes = []
                for M in ctms:
                    a, b, c, d, e, f = M
                    det = a * d - b * c
                    if abs(det) < 1e-9:
                        continue
                    pbx = [a * u + c * v + e for u, v in ((0, 0), (1, 0), (1, 1), (0, 1))]
                    pby = [b * u + d * v + f for u, v in ((0, 0), (1, 0), (1, 1), (0, 1))]
                    p_x1, p_x2 = min(pbx), max(pbx)
                    p_y1, p_y2 = min(pby), max(pby)
                    for (rx1, ry1, rx2, ry2) in redact_rects:
                        if rx2 <= p_x1 or rx1 >= p_x2 or ry2 <= p_y1 or ry1 >= p_y2:
                            continue   # no overlap with this placement
                        us, vs = [], []
                        for (px, py) in ((rx1, ry1), (rx2, ry1), (rx2, ry2), (rx1, ry2)):
                            us.append(( d * (px - e) - c * (py - f)) / det)
                            vs.append((-b * (px - e) + a * (py - f)) / det)
                        umin, umax = max(0.0, min(us)), min(1.0, max(us))
                        vmin, vmax = max(0.0, min(vs)), min(1.0, max(vs))
                        if umax <= umin or vmax <= vmin:
                            continue
                        col1 = max(0, min(W, int(umin * W)))
                        col2 = max(0, min(W, int(round(umax * W))))
                        row1 = max(0, min(H, int((1.0 - vmax) * H)))
                        row2 = max(0, min(H, int(round((1.0 - vmin) * H))))
                        if col2 > col1 and row2 > row1:
                            boxes.append((col1, row1, col2, row2))

                if not boxes:
                    continue

                try:
                    pil = pikepdf.PdfImage(obj).as_pil_image()
                    if pil.mode == 'L':
                        pil, ncomp, new_cs = pil.convert('L'), 1, '/DeviceGray'
                        fill = 0
                    else:
                        pil, ncomp, new_cs = pil.convert('RGB'), 3, '/DeviceRGB'
                        fill = (0, 0, 0)
                    draw = _PDraw.Draw(pil)
                    for (c1, r1, c2, r2) in boxes:
                        draw.rectangle([c1, r1, c2 - 1, r2 - 1], fill=fill)
                    obj.write(zlib.compress(pil.tobytes(), 6),
                              filter=pikepdf.Name('/FlateDecode'))
                    obj.ColorSpace = pikepdf.Name(new_cs)
                    obj.BitsPerComponent = 8
                    obj.Width, obj.Height = pil.size
                    for k in ('/Decode', '/DecodeParms', '/SMask', '/Mask'):
                        if k in obj:
                            del obj[k]
                    changed = True
                except Exception as dec_exc:
                    # Undecodable (exotic filter/colourspace).  We cannot paint a
                    # precise box, so black the whole image out — over-redaction,
                    # but never a recoverable leak.
                    logger.warning(f"[REDACT] image '{name}' undecodable ({dec_exc}); "
                                   f"blacking out the entire image to prevent a leak")
                    try:
                        cs = obj.get('/ColorSpace')
                        ncomp = 3 if (cs is not None and 'RGB' in str(cs)) else 1
                        obj.write(zlib.compress(b'\x00' * (W * H * ncomp), 6),
                                  filter=pikepdf.Name('/FlateDecode'))
                        obj.ColorSpace = pikepdf.Name('/DeviceRGB' if ncomp == 3 else '/DeviceGray')
                        obj.BitsPerComponent = 8
                        for k in ('/Decode', '/DecodeParms', '/SMask', '/Mask'):
                            if k in obj:
                                del obj[k]
                        changed = True
                    except Exception as blk_exc:
                        logger.error(f"[REDACT] could not black out '{name}': {blk_exc}")

            if not changed:
                return pdf_bytes
            out = io.BytesIO()
            pdf.save(out)
            logger.info(f"[REDACT] burned redactions into image content "
                        f"({len(placements)} placement group(s))")
            return out.getvalue()
        finally:
            pdf.close()
